from collections.abc import Iterator
import copy
from decimal import Decimal
from functools import lru_cache
import json
import re
from typing import TYPE_CHECKING
from typing import Any
from typing import Optional
from typing import Union
from typing import cast

from ddtrace import config
from ddtrace._trace.span import Span


if TYPE_CHECKING:
    from ddtrace.vendor import jsonpath


_MAX_TAG_VALUE_LENGTH = 5000

_DOT_BEFORE_BRACKET = re.compile(r"(?<!\.)\.\[")
_QUOTE_START = re.compile("['\"]")
_QUOTED_BODY = {"'": re.compile(r"'(?:\\.|[^'\\])*"), '"': re.compile(r'"(?:\\.|[^"\\])*')}
_BARE_BRACKET_NAMES = re.compile(r"\[\s*([A-Za-z_@][\w@-]*(?:\s*,\s*[A-Za-z_@][\w@-]*)*)\s*\]")


@lru_cache(maxsize=1)
def _get_jsonpath_environment() -> "jsonpath.JSONPathEnvironment":
    # Importing jsonpath also constructs its default environments, so defer the import
    # until a redaction path is compiled rather than paying this cost for every AWS client.
    from ddtrace.vendor import jsonpath

    class _JSONPathEnv(jsonpath.JSONPathEnvironment):
        filter_context_token = ""  # nosec B105 - not a credential; jsonpath-ng allowed "_" in field names

    return _JSONPathEnv()


def _quoted_spans(path: str) -> Iterator[tuple[int, int]]:
    # A later start of the same quote inside a failed attempt fails at the same place, so it is skipped.
    fails_before = {"'": 0, '"': 0}
    match = _QUOTE_START.search(path)
    while match is not None:
        start = match.start()
        quote = path[start]
        next_position = start + 1
        if start >= fails_before[quote]:
            end = cast("re.Match[str]", _QUOTED_BODY[quote].match(path, start)).end()
            if end < len(path) and path[end] == quote:
                yield start, end + 1
                next_position = end + 1
            else:
                fails_before[quote] = end
        match = _QUOTE_START.search(path, next_position)


def _quote_bare_bracket_names(path: str) -> str:
    """jsonpath-ng read "[Token]" as a field name; RFC 9535 reads it as a query matching nothing.

    Skips quoted names so "$['weird.[key]']" is left alone.
    """

    def quote(chunk: str) -> str:
        return _BARE_BRACKET_NAMES.sub(
            lambda m: "[%s]" % ",".join("'%s'" % n.strip() for n in m.group(1).split(",")), chunk
        )

    parts = []
    pos = 0
    for start, end in _quoted_spans(path):
        parts += [quote(path[pos:start]), path[start:end]]
        pos = end
    parts.append(quote(path[pos:]))
    return "".join(parts)


def _compile_redaction_path(path: str) -> Union["jsonpath.JSONPath", "jsonpath.CompoundJSONPath"]:
    from ddtrace.vendor import jsonpath

    environment = _get_jsonpath_environment()
    path = _quote_bare_bracket_names(path)
    try:
        return environment.compile(path)
    except jsonpath.JSONPathError:
        return environment.compile(_DOT_BEFORE_BRACKET.sub("[", path))  # jsonpath-ng allowed ".["


class AWSPayloadTagging:
    _INCOMPLETE_TAG = "_dd.payload_tags_incomplete"  # Set to True if MAX_TAGS is reached

    _REDACTION_PATHS_DEFAULTS = [
        # SNS
        "$..Attributes.KmsMasterKeyId",
        "$..Attributes.Token",
        # EventBridge
        "$..AuthParameters.OAuthParameters.OAuthHttpParameters.HeaderParameters[*].Value",
        "$..AuthParameters.OAuthParameters.OAuthHttpParameters.QueryStringParameters[*].Value",
        "$..AuthParameters.OAuthParameters.OAuthHttpParameters.BodyParameters[*].Value",
        "$..AuthParameters.InvocationHttpParameters.HeaderParameters[*].Value",
        "$..AuthParameters.InvocationHttpParameters.QueryStringParameters[*].Value",
        "$..AuthParameters.InvocationHttpParameters.BodyParameters[*].Value",
        "$..Targets[*].RedshiftDataParameters.Sql",
        "$..Targets[*].RedshiftDataParameters.Sqls",
        "$..Targets[*].AppSyncParameters.GraphQLOperation",
        # // S3
        "$..SSEKMSKeyId",
        "$..SSEKMSEncryptionContext",
    ]
    _REQUEST_REDACTION_PATHS_DEFAULTS = [
        # Sns
        "$..Attributes.PlatformCredential",
        "$..Attributes.PlatformPrincipal",
        "$..AWSAccountId",
        "$..Endpoint",
        "$..Token",
        "$..OneTimePassword",
        "$..phoneNumber",
        "$..PhoneNumber",
        # EventBridge
        "$..AuthParameters.BasicAuthParameters.Password",
        "$..AuthParameters.OAuthParameters.ClientParameters.ClientSecret",
        "$..AuthParameters.ApiKeyAuthParameters.ApiKeyValue",
        # S3
        "$..SSECustomerKey",
        "$..CopySourceSSECustomerKey",
        "$..RestoreRequest.OutputLocation.S3.Encryption.KMSKeyId",
    ]

    _RESPONSE_REDACTION_PATHS_DEFAULTS = [
        # // Sns
        "$..Endpoints.*.Token",
        "$..PlatformApplication.*.PlatformCredential",
        "$..PlatformApplication.*.PlatformPrincipal",
        "$..Subscriptions.*.Endpoint",
        "$..PhoneNumbers[*].PhoneNumber",
        "$..phoneNumbers[*]",
        # // S3
        "$..Credentials.SecretAccessKey",
        "$..Credentials.SessionToken",
    ]

    def __init__(self) -> None:
        self.current_tag_count = 0
        self.validated = False
        self.request_redaction_paths: Optional[list[Union[jsonpath.JSONPath, jsonpath.CompoundJSONPath]]] = None
        self.response_redaction_paths: Optional[list[Union[jsonpath.JSONPath, jsonpath.CompoundJSONPath]]] = None

    def expand_payload_as_tags(self, span: Span, result: dict[str, Any], key: str) -> None:
        """
        Expands the JSON payload from various AWS services into tags and sets them on the Span.
        """
        if not self.validated:
            self.request_redaction_paths = [_compile_redaction_path(p) for p in self._get_redaction_paths_request()]
            self.response_redaction_paths = [_compile_redaction_path(p) for p in self._get_redaction_paths_response()]
            self.validated = True

        if not self.request_redaction_paths and not self.response_redaction_paths:
            return

        if not result:
            return

        # we will be redacting at least one of request/response
        redacted_dict = copy.deepcopy(result)
        self.current_tag_count = 0
        if self.request_redaction_paths:
            self._redact_json(redacted_dict, span, self.request_redaction_paths)
        if self.response_redaction_paths:
            self._redact_json(redacted_dict, span, self.response_redaction_paths)

        # flatten the payload into span tags
        for key2, value in redacted_dict.items():
            escaped_sub_key = key2.replace(".", "\\.")
            self._tag_object(span, f"{key}.{escaped_sub_key}", value)
            if self.current_tag_count >= config.botocore.get("payload_tagging_max_tags"):
                return

    def _should_json_parse(self, obj: Any) -> bool:
        if isinstance(obj, (str, bytes)):
            return True
        return False

    def _validate_json_paths(self, paths: Optional[str]) -> bool:
        """
        Checks whether paths is "all" or all valid JSONPaths
        """
        if not paths:
            return False  # not enabled

        if paths == "all":
            return True  # enabled, use the defaults

        # otherwise validate that we have valid JSONPaths
        for path in paths.split(","):
            if path:
                # Require JSONPath to start with "$"
                if not path.startswith("$"):
                    return False
                try:
                    _compile_redaction_path(path)
                except Exception:
                    return False
            else:
                return False

        return True

    def _redact_json(
        self,
        data: dict[str, Any],
        span: Span,
        expressions: list[Union["jsonpath.JSONPath", "jsonpath.CompoundJSONPath"]],
    ) -> None:
        """
        Redact sensitive data in the JSON payload based on default and user-provided JSONPath expressions
        """
        for expression in expressions:
            for match in list(expression.finditer(data)):
                if match.parent is not None:
                    cast(Any, match.parent.obj)[match.parts[-1]] = "redacted"

    def _get_redaction_paths_response(self) -> list[str]:
        """
        Get the list of redaction paths, combining defaults with any user-provided JSONPaths.
        """
        if not config.botocore.get("payload_tagging_response"):
            return []

        response_redaction: str = config.botocore.get("payload_tagging_response")
        if self._validate_json_paths(response_redaction):
            if response_redaction == "all":
                return self._RESPONSE_REDACTION_PATHS_DEFAULTS + self._REDACTION_PATHS_DEFAULTS
            return (
                self._RESPONSE_REDACTION_PATHS_DEFAULTS + self._REDACTION_PATHS_DEFAULTS + response_redaction.split(",")
            )

        return []

    def _get_redaction_paths_request(self) -> list[str]:
        """
        Get the list of redaction paths, combining defaults with any user-provided JSONPaths.
        """
        if not config.botocore.get("payload_tagging_request"):
            return []

        request_redaction: str = config.botocore.get("payload_tagging_request")
        if self._validate_json_paths(request_redaction):
            if request_redaction == "all":
                return self._REQUEST_REDACTION_PATHS_DEFAULTS + self._REDACTION_PATHS_DEFAULTS
            return (
                self._REQUEST_REDACTION_PATHS_DEFAULTS + self._REDACTION_PATHS_DEFAULTS + request_redaction.split(",")
            )

        return []

    def _tag_object(self, span: Span, key: str, obj: Any, depth: int = 0) -> None:
        """
        Recursively expands the given AWS payload object and adds the values as flattened Span tags.
        It is not expected that AWS Payloads will be deeply nested so the number of recursive calls should be low.
        For example, the following (shortened payload object) becomes:
        {
            "ResponseMetadata": {
                "RequestId": "SOMEID",
                "HTTPHeaders": {
                    "x-amz-request-id": "SOMEID",
                    "content-length": "5",
                }
        }

        =>

        "aws.response.body.RequestId": "SOMEID"
        "aws.response.body.HTTPHeaders.x-amz-request-id": "SOMEID"
        "aws.response.body.HTTPHeaders.content-length": "5"
        """
        # if we've hit the maximum allowed tags, mark the expansion as incomplete
        if self.current_tag_count >= config.botocore.get("payload_tagging_max_tags"):
            span.set_tag(self._INCOMPLETE_TAG, "True")
            return
        if obj is None:
            self.current_tag_count += 1
            span.set_tag(key, obj)
            return
        if depth >= config.botocore.get("payload_tagging_max_depth"):
            self.current_tag_count += 1
            span.set_tag(
                key, str(obj)[:_MAX_TAG_VALUE_LENGTH]
            )  # at the maximum depth - set the tag without further expansion
            return
        depth += 1
        if self._should_json_parse(obj):
            try:
                parsed = json.loads(obj)
                self._tag_object(span, key, parsed, depth)
            except ValueError:
                self.current_tag_count += 1
                span.set_tag(key, str(obj)[:_MAX_TAG_VALUE_LENGTH])
            return
        if isinstance(obj, (int, float, Decimal)):
            self.current_tag_count += 1
            span.set_tag(key, str(obj))
            return
        if isinstance(obj, list):
            for k, v in enumerate(obj):
                self._tag_object(span, f"{key}.{k}", v, depth)
            return
        if hasattr(obj, "items"):
            for k, v in obj.items():
                escaped_key = str(k).replace(".", "\\.")
                self._tag_object(span, f"{key}.{escaped_key}", v, depth)
            return
        if hasattr(obj, "to_dict"):
            for k, v in obj.to_dict().items():
                escaped_key = str(k).replace(".", "\\.")
                self._tag_object(span, f"{key}.{escaped_key}", v, depth)
            return
        try:
            value_as_str = str(obj)
        except Exception:
            value_as_str = "UNKNOWN"
        self.current_tag_count += 1
        span.set_tag(key, value_as_str)
