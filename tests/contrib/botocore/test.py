import base64
import contextlib
import datetime
import io
import json
import sys
import unittest
from unittest import mock
import uuid
import zipfile

import botocore.exceptions
import botocore.session
from moto import mock_dynamodb
from moto import mock_ec2
from moto import mock_events
from moto import mock_kinesis
from moto import mock_kms
from moto import mock_lambda
from moto import mock_s3
from moto import mock_sns
from moto import mock_sqs
from moto import mock_stepfunctions
import pytest

from ddtrace._trace._span_link import SpanLink
from ddtrace._trace._span_pointer import _SpanPointerDirection
from ddtrace._trace.utils_botocore import span_tags
from tests.utils import get_128_bit_trace_id_from_headers


# Older version of moto used kinesis to mock firehose
try:
    from moto import mock_firehose
except ImportError:
    from moto import mock_kinesis as mock_firehose

from ddtrace import config
from ddtrace.constants import ERROR_MSG
from ddtrace.constants import ERROR_STACK
from ddtrace.constants import ERROR_TYPE
from ddtrace.contrib.internal.botocore.patch import patch
from ddtrace.contrib.internal.botocore.patch import patch_submodules
from ddtrace.contrib.internal.botocore.patch import unpatch
from ddtrace.ext import aws
from ddtrace.internal.compat import PYTHON_VERSION_INFO
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY_BASE_64
from ddtrace.internal.schema.default import DEFAULT_SPAN_SERVICE_NAME
from ddtrace.internal.utils.version import parse_version
from ddtrace.propagation.http import HTTP_HEADER_PARENT_ID
from ddtrace.trace import Span
from tests.utils import TracerTestCase
from tests.utils import assert_is_measured
from tests.utils import assert_span_http_status_code
from tests.utils import snapshot


# Parse botocore.__version_ from "1.9.0" to (1, 9, 0)
BOTOCORE_VERSION = parse_version(botocore.__version__)

# Span data which isn't static to ignore in the snapshots.
snapshot_ignores = [
    "meta.aws.response.body.HTTPHeaders.date",
    "meta.aws.requestid",
    "meta.aws.response.body.RequestId",
    "meta.aws.response.body.HTTPHeaders.content-length",
    "meta.aws.response.body.HTTPHeaders.x-amzn-requestid",
    "meta.error.stack",
    "meta.aws.response.body.HTTPHeaders.x-amz-crc32",
    "metrics.retry_attempts",
]


def get_zip_lambda():
    code = """
def lambda_handler(event, context):
    return event
"""
    zip_output = io.BytesIO()
    zip_file = zipfile.ZipFile(zip_output, "w", zipfile.ZIP_DEFLATED)
    zip_file.writestr("lambda_function.py", code)
    zip_file.close()
    zip_output.seek(0)
    return zip_output.read()


@pytest.mark.skipif(BOTOCORE_VERSION >= (1, 34, 131), reason="Test is incompatible with botocore>=1.34.131")
class BotocoreTest(TracerTestCase):
    """Botocore integration testsuite"""

    @mock_sqs
    def setUp(self):
        super().setUp()
        patch()
        patch_submodules(True)

        self.session = botocore.session.get_session()
        self.session.set_credentials(access_key="access-key", secret_key="secret-key")

        self.queue_name = "Test"
        self.sqs_client = self.session.create_client(
            "sqs", region_name="us-east-1", endpoint_url="http://localhost:4566"
        )
        for queue_url in self.sqs_client.list_queues().get("QueueUrls", []):
            self.sqs_client.delete_queue(QueueUrl=queue_url)

        self.sqs_test_queue = self.sqs_client.create_queue(QueueName=self.queue_name)

        # Clear any spans that might have been generated during setUp before DummyWriter was active
        self.reset()

        # Setting the validated flag to False ensures the redaction paths configurations are re-validated
        # FIXME: Ensure AWSPayloadTagging._REQUEST_REDACTION_PATHS_DEFAULTS is always in sync with
        # config.botocore.payload_tagging_request
        # FIXME: Ensure AWSPayloadTagging._RESPONSE_REDACTION_PATHS_DEFAULTS is always in sync with
        # config.botocore.payload_tagging_response
        span_tags._PAYLOAD_TAGGER.validated = False

    def tearDown(self):
        super().tearDown()

        unpatch()
        self.sqs_client.delete_queue(QueueUrl=self.queue_name)

    def get_spans(self):
        """Override to filter out urllib3 spans that are captured alongside botocore spans."""
        spans = super().get_spans()
        return [s for s in spans if s.name != "urllib3.request"]

    @contextlib.contextmanager
    def _unique_lambda_function(self, lamb):
        """Create a uniquely named Lambda function and delete it on exit."""
        function_name = f"ddtrace-test-{uuid.uuid4()}"
        lamb.create_function(
            FunctionName=function_name,
            Runtime="python3.8",
            Role="test-iam-role",
            Handler="lambda_function.lambda_handler",
            Code={
                "ZipFile": get_zip_lambda(),
            },
            Publish=True,
            Timeout=30,
            MemorySize=128,
        )
        try:
            yield function_name
        finally:
            lamb.delete_function(FunctionName=function_name)

    @mock_ec2
    @mock_s3
    def test_patch_submodules(self):
        patch_submodules(["s3"])
        ec2 = self.session.create_client("ec2", region_name="us-west-2")

        ec2.describe_instances()

        spans = self.get_spans()
        assert spans == []

        s3 = self.session.create_client("s3", region_name="us-west-2")

        s3.list_buckets()
        s3.list_buckets()

        spans = self.get_spans()
        assert spans

    @mock_ec2
    def test_traced_client(self):
        ec2 = self.session.create_client("ec2", region_name="us-west-2")

        ec2.describe_instances()

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert_is_measured(span)
        assert span.get_tag("aws.agent") == "botocore"
        assert span.get_tag("aws.region") == "us-west-2"
        assert span.get_tag("region") == "us-west-2"
        assert span.get_tag("aws.partition") == "aws"
        assert span.get_tag("aws.operation") == "DescribeInstances"
        assert span.get_tag("aws.requestid") == "fdcdcab1-ae5c-489e-9c33-4637c5dda355"
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_span_http_status_code(span, 200)
        assert span.get_metric("retry_attempts") == 0
        assert span.service == "aws.ec2"
        assert span.resource == "ec2.describeinstances"
        assert span.name == "ec2.command"
        assert span.span_type == "http"

    @mock_ec2
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_schematized_ec2_call_default(self):
        ec2 = self.session.create_client("ec2", region_name="us-west-2")

        ec2.describe_instances()

        spans = self.get_spans()
        span = spans[0]
        assert span.service == "aws.ec2", f"Expected 'aws.ec2' but got {span.service}"
        assert span.name == "ec2.command"

    @mock_ec2
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_ec2_call_v0(self):
        ec2 = self.session.create_client("ec2", region_name="us-west-2")

        ec2.describe_instances()

        spans = self.get_spans()
        span = spans[0]
        assert span.service == "aws.ec2", f"Expected 'aws.ec2' but got {span.service}"
        assert span.name == "ec2.command"

    @mock_ec2
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_ec2_call_v1(self):
        ec2 = self.session.create_client("ec2", region_name="us-west-2")

        ec2.describe_instances()

        spans = self.get_spans()
        span = spans[0]
        assert span.service == "mysvc", f"Expected 'mysvc' but got {span.service}"
        assert span.name == "aws.ec2.request"

    @mock_ec2
    @TracerTestCase.run_in_subprocess(env_overrides=dict())
    def test_schematized_unspecified_service_ec2_call_default(self):
        ec2 = self.session.create_client("ec2", region_name="us-west-2")

        ec2.describe_instances()

        spans = self.get_spans()
        span = spans[0]
        assert span.service == "aws.ec2", f"Expected 'aws.ec2' but got {span.service}"
        assert span.name == "ec2.command"

    @mock_ec2
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_unspecified_service_ec2_call_v0(self):
        ec2 = self.session.create_client("ec2", region_name="us-west-2")

        ec2.describe_instances()

        spans = self.get_spans()
        span = spans[0]
        assert span.service == "aws.ec2", f"Expected 'aws.ec2' but got {span.service}"
        assert span.name == "ec2.command"

    @mock_ec2
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_unspecified_service_ec2_call_v1(self):
        ec2 = self.session.create_client("ec2", region_name="us-west-2")

        ec2.describe_instances()

        spans = self.get_spans()
        span = spans[0]
        assert span.service == DEFAULT_SPAN_SERVICE_NAME, (
            f"Expected 'internal.schema.DEFAULT_SPAN_SERVICE_NAME' but got {span.service}"
        )
        assert span.name == "aws.ec2.request"

    @mock_dynamodb
    def test_dynamodb_put_get(self):
        ddb = self.session.create_client("dynamodb", region_name="us-west-2")

        with self.override_config("botocore", dict(instrument_internals=True)):
            ddb.create_table(
                TableName="foobar",
                AttributeDefinitions=[{"AttributeName": "myattr", "AttributeType": "S"}],
                KeySchema=[{"AttributeName": "myattr", "KeyType": "HASH"}],
                BillingMode="PAY_PER_REQUEST",
            )
            ddb.put_item(TableName="foobar", Item={"myattr": {"S": "baz"}})
            ddb.get_item(TableName="foobar", Key={"myattr": {"S": "baz"}})

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 6
        assert_is_measured(span)
        assert span.get_tag("aws.operation") == "CreateTable"
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.dynamodb"
        assert span.resource == "dynamodb.createtable"

        span = spans[1]
        assert span.name == "botocore.parsers.parse"
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert span.service == "aws.dynamodb"
        assert span.resource == "botocore.parsers.parse"

        span = spans[2]
        assert span.get_tag("aws.operation") == "PutItem"
        # Since the dynamodb_primary_key_names_for_tables isn't configured, we
        # cannot create span pointers for this item.
        assert not span._get_links()

    @mock_dynamodb
    def test_dynamodb_put_get_with_table_primary_key_mapping(self):
        ddb = self.session.create_client("dynamodb", region_name="us-west-2")

        with self.override_config(
            "botocore",
            dict(
                instrument_internals=True,
                dynamodb_primary_key_names_for_tables={
                    "foobar": {"myattr"},
                },
            ),
        ):
            ddb.create_table(
                TableName="foobar",
                AttributeDefinitions=[{"AttributeName": "myattr", "AttributeType": "S"}],
                KeySchema=[{"AttributeName": "myattr", "KeyType": "HASH"}],
                BillingMode="PAY_PER_REQUEST",
            )
            ddb.put_item(TableName="foobar", Item={"myattr": {"S": "baz"}})
            ddb.get_item(TableName="foobar", Key={"myattr": {"S": "baz"}})

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 6
        assert_is_measured(span)
        assert span.get_tag("aws.operation") == "CreateTable"
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.dynamodb"
        assert span.resource == "dynamodb.createtable"

        span = spans[1]
        assert span.name == "botocore.parsers.parse"
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert span.service == "aws.dynamodb"
        assert span.resource == "botocore.parsers.parse"

        span = spans[2]
        assert span.get_tag("aws.operation") == "PutItem"
        # This span pointer is only available if the
        # dynamodb_primary_key_names_for_tables is properly configured with the
        # table and its primary key field names.
        assert span._get_links() == [
            SpanLink(
                trace_id=0,
                span_id=0,
                attributes={
                    "link.kind": "span-pointer",
                    "ptr.kind": "aws.dynamodb.item",
                    "ptr.dir": _SpanPointerDirection.DOWNSTREAM.value,
                    # We have more detailed tests for the hashing behavior
                    # elsewhere. Here we just want to make sure that the pointer is
                    # correctly attached to the span.
                    "ptr.hash": "de960284e8cba01c46f87b102ab1c9cb",
                },
                _skip_validation=True,
            ),
        ]

    @mock_dynamodb
    def test_dynamodb_put_get_with_broken_table_primary_key_mapping(self):
        ddb = self.session.create_client("dynamodb", region_name="us-west-2")

        with self.override_config(
            "botocore",
            dict(
                instrument_internals=True,
                dynamodb_primary_key_names_for_tables={
                    "foobar": {"myattr", "other_attr", "impossible_third_attr"},
                },
            ),
        ):
            ddb.create_table(
                TableName="foobar",
                AttributeDefinitions=[{"AttributeName": "myattr", "AttributeType": "S"}],
                KeySchema=[{"AttributeName": "myattr", "KeyType": "HASH"}],
                BillingMode="PAY_PER_REQUEST",
            )
            ddb.put_item(TableName="foobar", Item={"myattr": {"S": "baz"}})
            ddb.get_item(TableName="foobar", Key={"myattr": {"S": "baz"}})

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 6
        assert_is_measured(span)
        assert span.get_tag("aws.operation") == "CreateTable"
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.dynamodb"
        assert span.resource == "dynamodb.createtable"

        span = spans[1]
        assert span.name == "botocore.parsers.parse"
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert span.service == "aws.dynamodb"
        assert span.resource == "botocore.parsers.parse"

        span = spans[2]
        assert span.get_tag("aws.operation") == "PutItem"
        # The rest of the logic should have worked but since the config is
        # malformed with unexpectedly three key attributes, we cannot actually
        # create the span pointers.
        assert not span._get_links()

    @mock_s3
    def test_s3_client(self):
        s3 = self.session.create_client("s3", region_name="us-west-2")

        s3.list_buckets()
        s3.list_buckets()

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 2
        assert_is_measured(span)
        assert span.get_tag("aws.operation") == "ListBuckets"
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.s3"
        assert span.resource == "s3.listbuckets"

        assert not span._get_links(), "no links, i.e. no span pointers"

        # testing for span error
        self.reset()
        try:
            s3.list_objects(bucket="mybucket")
        except Exception:
            spans = self.get_spans()
            assert spans
            span = spans[0]
            assert span.error == 1
            assert span.resource == "s3.listobjects"

    @mock_s3
    def test_s3_head_404_default(self):
        """
        By default we do not attach exception information to s3 HeadObject
        API calls with a 404 response
        """
        s3 = self.session.create_client("s3", region_name="us-west-2")

        # We need a bucket for this test
        s3.create_bucket(Bucket="test", CreateBucketConfiguration=dict(LocationConstraint="us-west-2"))
        try:
            with pytest.raises(botocore.exceptions.ClientError):
                s3.head_object(Bucket="test", Key="unknown")
        finally:
            # Make sure to always delete the bucket after we are done
            s3.delete_bucket(Bucket="test")

        spans = self.get_spans()
        assert len(spans) == 3

        head_object = spans[1]
        assert head_object.name == "s3.command"
        assert head_object.resource == "s3.headobject"
        assert head_object.error == 0
        for t in (ERROR_MSG, ERROR_STACK, ERROR_TYPE):
            assert head_object.get_tag(t) is None

    @mock_s3
    def test_s3_head_404_as_errors(self):
        """
        When add 404 as a error status for "s3.headobject" operation
            we attach exception information to S3 HeadObject 404 responses
        """
        s3 = self.session.create_client("s3", region_name="us-west-2")

        # We need a bucket for this test
        s3.create_bucket(Bucket="test", CreateBucketConfiguration=dict(LocationConstraint="us-west-2"))

        config.botocore.operations["s3.headobject"].error_statuses = "404,500-599"
        try:
            with pytest.raises(botocore.exceptions.ClientError):
                s3.head_object(Bucket="test", Key="unknown")
        finally:
            # Make sure we reset the config when we are done
            del config.botocore.operations["s3.headobject"]

            # Make sure to always delete the bucket after we are done
            s3.delete_bucket(Bucket="test")

        spans = self.get_spans()
        assert len(spans) == 3

        head_object = spans[1]
        assert head_object.name == "s3.command"
        assert head_object.resource == "s3.headobject"
        assert head_object.error == 1
        for t in (ERROR_MSG, ERROR_STACK, ERROR_TYPE):
            assert head_object.get_tag(t) is not None

    def _test_s3_put(self):
        s3 = self.session.create_client("s3", region_name="us-west-2")
        params = {
            "Bucket": "mybucket",
            "CreateBucketConfiguration": {
                "LocationConstraint": "us-west-2",
            },
        }
        s3.create_bucket(**params)
        params = dict(Key="foo", Bucket="mybucket", Body=b"bar")
        s3.put_object(**params)

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 2
        assert span.get_tag("aws.operation") == "CreateBucket"
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.s3"
        assert span.resource == "s3.createbucket"
        assert spans[1].get_tag("aws.operation") == "PutObject"
        assert spans[1].get_tag("component") == "botocore"
        assert spans[1].get_tag("span.kind"), "client"
        assert spans[1].resource == "s3.putobject"
        return spans[1]

    @mock_s3
    def test_s3_put(self):
        span = self._test_s3_put()
        assert span.get_tag("aws.s3.bucket_name") == "mybucket"
        assert span.get_tag("bucketname") == "mybucket"

        assert span._get_links() == [
            SpanLink(
                trace_id=0,
                span_id=0,
                attributes={
                    "link.kind": "span-pointer",
                    "ptr.kind": "aws.s3.object",
                    "ptr.dir": _SpanPointerDirection.DOWNSTREAM.value,
                    # We have more detailed tests for the hashing behavior
                    # elsewhere. Here we just want to make sure that the pointer is
                    # correctly attached to the span.
                    "ptr.hash": "def44fdefcd83bc907515567dc742be1",
                },
                _skip_validation=True,
            ),
        ]

    @mock_s3
    def test_s3_put_with_add_span_pointers_false(self):
        with self.override_config("botocore", dict(add_span_pointers=False)):
            span = self._test_s3_put()
            assert span.get_tag("aws.s3.bucket_name") == "mybucket"
            assert span.get_tag("bucketname") == "mybucket"

            assert span._get_links() == []

    @mock_s3
    def test_s3_put_no_params(self):
        with self.override_config("botocore", dict(tag_no_params=True)):
            span = self._test_s3_put()
            assert span.get_tag("aws.s3.bucket_name") is None
            assert span.get_tag("bucketname") is None
            assert span.get_tag("params.Key") is None
            assert span.get_tag("params.Bucket") is None
            assert span.get_tag("params.Body") is None
            assert span.get_tag("component") == "botocore"

            # We still create the link since we're hashing the parameter data.
            assert span._get_links() == [
                SpanLink(
                    trace_id=0,
                    span_id=0,
                    attributes={
                        "link.kind": "span-pointer",
                        "ptr.kind": "aws.s3.object",
                        "ptr.dir": _SpanPointerDirection.DOWNSTREAM.value,
                        # We have more detailed tests for the hashing behavior
                        # elsewhere. Here we just want to make sure that the pointer is
                        # correctly attached to the span.
                        "ptr.hash": "def44fdefcd83bc907515567dc742be1",
                    },
                    _skip_validation=True,
                ),
            ]

    @mock_s3
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_BOTOCORE_SERVICE="botocore"))
    def test_service_name_override(self):
        s3 = self.session.create_client("s3", region_name="us-west-2")

        params = {
            "Bucket": "mybucket",
            "CreateBucketConfiguration": {
                "LocationConstraint": "us-west-2",
            },
        }
        s3.create_bucket(**params)
        params = dict(Key="foo", Bucket="mybucket", Body=b"bar")
        s3.put_object(**params)

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert span.service == "botocore.s3", f"Expected 'botocore.s3' but got {span.service}"

        cfg = config.botocore
        cfg["service"] = "boto-service"

        s3.list_buckets()
        spans = self.get_spans()
        assert spans
        span = spans[-1]

        assert span.service == "boto-service.s3", f"Expected 'boto-service.s3' but got {span.service}"

    @mock_s3
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_schematized_s3_client_default(self):
        s3 = self.session.create_client("s3", region_name="us-west-2")

        s3.list_buckets()

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert span.service == "aws.s3", f"Expected 'aws.s3' but got {span.service}"
        assert span.name == "s3.command"

    @mock_s3
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_s3_client_v0(self):
        s3 = self.session.create_client("s3", region_name="us-west-2")

        s3.list_buckets()

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert span.service == "aws.s3", f"Expected 'aws.s3' but got {span.service}"
        assert span.name == "s3.command"

    @mock_s3
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_s3_client_v1(self):
        s3 = self.session.create_client("s3", region_name="us-west-2")

        s3.list_buckets()

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert span.service == "mysvc", f"Expected 'mysvc' but got {span.service}"
        assert span.name == "aws.s3.request"

    @mock_s3
    @TracerTestCase.run_in_subprocess(env_overrides=dict())
    def test_schematized_unspecified_service_s3_client_default(self):
        s3 = self.session.create_client("s3", region_name="us-west-2")

        s3.list_buckets()

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert span.service == "aws.s3"
        assert span.name == "s3.command"

    @mock_s3
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_unspecified_service_s3_client_v0(self):
        s3 = self.session.create_client("s3", region_name="us-west-2")

        s3.list_buckets()

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert span.service == "aws.s3"
        assert span.name == "s3.command"

    @mock_s3
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_unspecified_service_s3_client_v1(self):
        s3 = self.session.create_client("s3", region_name="us-west-2")

        s3.list_buckets()

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert span.service == DEFAULT_SPAN_SERVICE_NAME
        assert span.name == "aws.s3.request"

    def _test_sqs_client(self):
        self.sqs_client.delete_queue(QueueUrl=self.queue_name)  # Delete so we can test create_queue spans
        self.reset()  # Clear spans from delete_queue

        self.sqs_test_queue = self.sqs_client.create_queue(QueueName=self.queue_name)

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.get_tag("aws.region") == "us-east-1"
        assert span.get_tag("region") == "us-east-1"
        assert span.get_tag("aws.partition") == "aws"
        assert span.get_tag("aws.operation") == "CreateQueue"
        assert span.get_tag("component") == "botocore"
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.sqs"
        assert span.resource == "sqs.createqueue"
        return span

    @mock_sqs
    def test_sqs_client(self):
        span = self._test_sqs_client()
        assert span.get_tag("aws.sqs.queue_name") == "Test"
        assert span.get_tag("region") == "us-east-1"
        assert span.get_tag("aws_service") == "sqs"
        assert span.get_tag("queuename") == "Test"
        assert span.get_tag("component") == "botocore"
        # CreateQueue only carries QueueName, so there is no queue URL to tag
        assert span.get_tag("aws.sqs.queue.url") is None

    @mock_sqs
    def test_sqs_client_queue_url(self):
        queue_url = self.sqs_test_queue["QueueUrl"]
        self.sqs_client.send_message(QueueUrl=queue_url, MessageBody="world")
        spans = self.get_spans()
        assert len(spans) == 1
        span = spans[0]
        assert span.get_tag("aws.operation") == "SendMessage"
        assert span.get_tag("aws.sqs.queue.url") == queue_url
        assert span.get_tag("aws.sqs.queue_name") == "Test"

    @mock_sqs
    def test_sqs_client_queue_url_no_params(self):
        with self.override_config("botocore", dict(tag_no_params=True)):
            self.sqs_client.send_message(QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world")
            spans = self.get_spans()
            assert len(spans) == 1
            assert spans[0].get_tag("aws.sqs.queue.url") is None

    @mock_sqs
    def test_sqs_client_no_params(self):
        with self.override_config("botocore", dict(tag_no_params=True)):
            span = self._test_sqs_client()
            assert span.get_tag("aws.sqs.queue_name") is None
            assert span.get_tag("queuename") is None
            assert span.get_tag("params.MessageBody") is None

    @mock_sqs
    def test_sqs_send_message_non_url_queue(self):
        self.sqs_client.send_message(QueueUrl="Test", MessageBody="world")
        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.get_tag("aws.operation") == "SendMessage"
        assert span.resource == "sqs.sendmessage"
        assert span.get_tag("aws.sqs.queue.url") is None

    @mock_sqs
    def test_sqs_send_message_distributed_tracing_off(self):
        with self.override_config("botocore", dict(distributed_tracing=False)):
            self.sqs_client.send_message(QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world")
            spans = self.get_spans()
            assert spans
            span = spans[0]
            assert len(spans) == 1
            assert span.get_tag("aws.region") == "us-east-1"
            assert span.get_tag("region") == "us-east-1"
            assert span.get_tag("aws.partition") == "aws"
            assert span.get_tag("aws.operation") == "SendMessage"
            assert span.get_tag("params.MessageBody") is None
            assert span.get_tag("component") == "botocore"
            assert span.get_tag("span.kind"), "client"
            assert_is_measured(span)
            assert_span_http_status_code(span, 200)
            assert span.service == "aws.sqs"
            assert span.resource == "sqs.sendmessage"
            assert span.get_tag("params.MessageAttributes._datadog.StringValue") is None
            response = self.sqs_client.receive_message(
                QueueUrl=self.sqs_test_queue["QueueUrl"],
                MessageAttributeNames=["_datadog"],
                WaitTimeSeconds=2,
            )
            assert len(response["Messages"]) == 1
            trace_in_message = "MessageAttributes" in response["Messages"][0]
            assert trace_in_message is False

    @mock_sqs
    def test_sqs_send_message_distributed_tracing_on(self):
        with self.override_config("botocore", dict(distributed_tracing=True, propagation_enabled=True)):
            self.sqs_client.send_message(QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world")
            spans = self.get_spans()
            assert spans
            produce_span = spans[0]
            assert len(spans) == 1
            assert produce_span.get_tag("aws.region") == "us-east-1"
            assert produce_span.get_tag("region") == "us-east-1"
            assert produce_span.get_tag("aws.operation") == "SendMessage"
            assert produce_span.get_tag("params.MessageBody") is None
            assert produce_span.get_tag("component") == "botocore"
            assert produce_span.get_tag("span.kind"), "client"
            assert_is_measured(produce_span)
            assert_span_http_status_code(produce_span, 200)
            assert produce_span.service == "aws.sqs"
            assert produce_span.resource == "sqs.sendmessage"
            response = self.sqs_client.receive_message(
                QueueUrl=self.sqs_test_queue["QueueUrl"],
                MessageAttributeNames=["All"],
                WaitTimeSeconds=5,
            )
            assert len(response["Messages"]) == 1
            trace_in_message = "MessageAttributes" in response["Messages"][0]
            assert trace_in_message is True

            spans = self.get_spans()
            assert spans
            consume_span = spans[1]
            assert len(spans) == 2

            assert consume_span.parent_id == produce_span.span_id
            assert consume_span.trace_id == produce_span.trace_id

    def test_distributed_tracing_sns_to_sqs_works(self):
        # DEV: We want to mock time to ensure we only create a single bucket
        self._test_distributed_tracing_sns_to_sqs(False)

    @mock.patch.object(sys.modules["ddtrace.contrib.internal.botocore.services.sqs"], "_encode_data")
    def test_distributed_tracing_sns_to_sqs_raw_delivery(self, mock_encode):
        """
        Moto doesn't currently handle raw delivery message handling quite correctly.
        In the real world, AWS will encode data for us. Moto does not.

        So, we patch our code here to encode the data
        """

        def _moto_compatible_encode(trace_data):
            return base64.b64encode(json.dumps(trace_data).encode("utf-8"))

        mock_encode.side_effect = _moto_compatible_encode
        self._test_distributed_tracing_sns_to_sqs(True)

    @mock_sns
    @mock_sqs
    def _test_distributed_tracing_sns_to_sqs(self, raw_message_delivery):
        with self.override_config("botocore", dict(distributed_tracing=True, propagation_enabled=True)):
            with mock.patch("time.time") as mt:
                mt.return_value = 1642544540

                sns = self.session.create_client("sns", region_name="us-east-1", endpoint_url="http://localhost:4566")

                topic = sns.create_topic(Name="testTopic")

                topic_arn = topic["TopicArn"]
                sqs_url = self.sqs_test_queue["QueueUrl"]
                url_parts = sqs_url.split("/")
                sqs_arn = "arn:aws:sqs:{}:{}:{}".format("us-east-1", url_parts[-2], url_parts[-1])
                subscription = sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=sqs_arn)

                if raw_message_delivery:
                    sns.set_subscription_attributes(
                        SubscriptionArn=subscription["SubscriptionArn"],
                        AttributeName="RawMessageDelivery",
                        AttributeValue="true",
                    )
                self.reset()  # Clear spans from setup operations

                sns.publish(TopicArn=topic_arn, Message="test")

                # get SNS messages via SQS
                response = self.sqs_client.receive_message(QueueUrl=self.sqs_test_queue["QueueUrl"], WaitTimeSeconds=2)

                # clean up resources
                sns.delete_topic(TopicArn=topic_arn)

                spans = self.get_spans()
                assert spans
                assert len(spans) == 3
                assert spans[0].resource == "sns.publish"
                assert spans[1].resource == "sqs.receivemessage"
                assert spans[2].resource == "sns.deletetopic"
                publish_span = spans[0]
                assert publish_span.get_tag("aws.region") == "us-east-1"
                assert publish_span.get_tag("region") == "us-east-1"
                assert publish_span.get_tag("aws.operation") == "Publish"
                assert publish_span.get_tag("params.MessageBody") is None
                assert publish_span.get_tag("component") == "botocore"
                assert publish_span.get_tag("span.kind"), "client"
                assert_is_measured(publish_span)
                assert_span_http_status_code(publish_span, 200)
                assert publish_span.service == "aws.sns"
                assert publish_span.resource == "sns.publish"

                assert len(response["Messages"]) == 1
                if raw_message_delivery:
                    trace_in_message = "MessageAttributes" in response["Messages"][0]
                else:
                    trace_in_message = "MessageAttributes" in response["Messages"][0]["Body"]
                assert trace_in_message is True

                consume_span = spans[1]

                assert consume_span.parent_id == publish_span.span_id
                assert consume_span.trace_id == publish_span.trace_id

    @mock_sqs
    def test_sqs_send_message_trace_injection_with_max_message_attributes(self):
        message_attributes = {
            "one": {"DataType": "String", "StringValue": "one"},
            "two": {"DataType": "String", "StringValue": "two"},
            "three": {"DataType": "String", "StringValue": "three"},
            "four": {"DataType": "String", "StringValue": "four"},
            "five": {"DataType": "String", "StringValue": "five"},
            "six": {"DataType": "String", "StringValue": "six"},
            "seven": {"DataType": "String", "StringValue": "seven"},
            "eight": {"DataType": "String", "StringValue": "eight"},
            "nine": {"DataType": "String", "StringValue": "nine"},
            "ten": {"DataType": "String", "StringValue": "ten"},
        }
        self.sqs_client.send_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world", MessageAttributes=message_attributes
        )
        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.get_tag("aws.region") == "us-east-1"
        assert span.get_tag("region") == "us-east-1"
        assert span.get_tag("aws.operation") == "SendMessage"
        assert span.get_tag("params.MessageBody") is None
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.sqs"
        assert span.resource == "sqs.sendmessage"
        trace_json = span.get_tag("params.MessageAttributes._datadog.StringValue")
        assert trace_json is None
        response = self.sqs_client.receive_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"],
            MessageAttributeNames=["_datadog"],
            WaitTimeSeconds=2,
        )
        assert len(response["Messages"]) == 1
        trace_in_message = "MessageAttributes" in response["Messages"][0]
        assert trace_in_message is False

    @mock_sqs
    def test_sqs_send_message_batch_trace_injection_with_no_message_attributes(self):
        entries = [
            {
                "Id": "1",
                "MessageBody": "ironmaiden",
            }
        ]
        self.sqs_client.send_message_batch(QueueUrl=self.sqs_test_queue["QueueUrl"], Entries=entries)
        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.get_tag("aws.region") == "us-east-1"
        assert span.get_tag("region") == "us-east-1"
        assert span.get_tag("aws.operation") == "SendMessageBatch"
        assert span.get_tag("params.MessageBody") is None
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.sqs"
        assert span.resource == "sqs.sendmessagebatch"
        response = self.sqs_client.receive_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"],
            MessageAttributeNames=["_datadog"],
            WaitTimeSeconds=2,
        )
        assert len(response["Messages"]) == 1
        trace_json_message = response["Messages"][0]["MessageAttributes"]["_datadog"]["StringValue"]
        trace_data_in_message = json.loads(trace_json_message)
        assert get_128_bit_trace_id_from_headers(trace_data_in_message) == span.trace_id
        assert trace_data_in_message[HTTP_HEADER_PARENT_ID] == str(span.span_id)

    @mock_sqs
    def test_sqs_send_message_batch_trace_injection_with_message_attributes(self):
        entries = [
            {
                "Id": "1",
                "MessageBody": "ironmaiden",
                "MessageAttributes": {
                    "one": {"DataType": "String", "StringValue": "one"},
                    "two": {"DataType": "String", "StringValue": "two"},
                    "three": {"DataType": "String", "StringValue": "three"},
                    "four": {"DataType": "String", "StringValue": "four"},
                    "five": {"DataType": "String", "StringValue": "five"},
                    "six": {"DataType": "String", "StringValue": "six"},
                    "seven": {"DataType": "String", "StringValue": "seven"},
                    "eight": {"DataType": "String", "StringValue": "eight"},
                    "nine": {"DataType": "String", "StringValue": "nine"},
                },
            }
        ]

        self.sqs_client.send_message_batch(QueueUrl=self.sqs_test_queue["QueueUrl"], Entries=entries)
        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.get_tag("aws.region") == "us-east-1"
        assert span.get_tag("region") == "us-east-1"
        assert span.get_tag("aws.operation") == "SendMessageBatch"
        assert span.get_tag("params.MessageBody") is None
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.sqs"
        assert span.resource == "sqs.sendmessagebatch"
        response = self.sqs_client.receive_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"],
            MessageAttributeNames=["_datadog"],
            WaitTimeSeconds=2,
        )
        assert len(response["Messages"]) == 1
        trace_json_message = response["Messages"][0]["MessageAttributes"]["_datadog"]["StringValue"]
        trace_data_in_message = json.loads(trace_json_message)
        assert get_128_bit_trace_id_from_headers(trace_data_in_message) == span.trace_id
        assert trace_data_in_message[HTTP_HEADER_PARENT_ID] == str(span.span_id)

    @mock_sqs
    def test_sqs_send_message_batch_trace_injection_with_max_message_attributes(self):
        entries = [
            {
                "Id": "1",
                "MessageBody": "ironmaiden",
                "MessageAttributes": {
                    "one": {"DataType": "String", "StringValue": "one"},
                    "two": {"DataType": "String", "StringValue": "two"},
                    "three": {"DataType": "String", "StringValue": "three"},
                    "four": {"DataType": "String", "StringValue": "four"},
                    "five": {"DataType": "String", "StringValue": "five"},
                    "six": {"DataType": "String", "StringValue": "six"},
                    "seven": {"DataType": "String", "StringValue": "seven"},
                    "eight": {"DataType": "String", "StringValue": "eight"},
                    "nine": {"DataType": "String", "StringValue": "nine"},
                    "ten": {"DataType": "String", "StringValue": "ten"},
                },
            }
        ]

        self.sqs_client.send_message_batch(QueueUrl=self.sqs_test_queue["QueueUrl"], Entries=entries)
        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.get_tag("aws.region") == "us-east-1"
        assert span.get_tag("region") == "us-east-1"
        assert span.get_tag("aws.operation") == "SendMessageBatch"
        assert span.get_tag("params.MessageBody") is None
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.sqs"
        assert span.resource == "sqs.sendmessagebatch"
        response = self.sqs_client.receive_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"],
            MessageAttributeNames=["_datadog"],
            WaitTimeSeconds=2,
        )
        assert len(response["Messages"]) == 1
        trace_in_message = "MessageAttributes" in response["Messages"][0]
        assert trace_in_message is False

    @mock_sqs
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_schematized_sqs_client_default(self):
        self.sqs_client.send_message(QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world")
        self.sqs_client.send_message_batch(
            QueueUrl=self.sqs_test_queue["QueueUrl"], Entries=[{"Id": "1", "MessageBody": "hello"}]
        )
        self.sqs_client.receive_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"],
            MessageAttributeNames=["_datadog"],
            WaitTimeSeconds=2,
        )

        spans = self.get_spans()
        assert spans[0].service == "aws.sqs"
        assert spans[0].name == "sqs.command"
        assert spans[1].service == "aws.sqs"
        assert spans[1].name == "sqs.command"
        assert spans[2].service == "aws.sqs"
        assert spans[2].name == "sqs.command"

    @mock_sqs
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_sqs_client_v0(self):
        self.sqs_client.send_message(QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world")
        self.sqs_client.send_message_batch(
            QueueUrl=self.sqs_test_queue["QueueUrl"], Entries=[{"Id": "1", "MessageBody": "hello"}]
        )
        self.sqs_client.receive_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"],
            MessageAttributeNames=["_datadog"],
            WaitTimeSeconds=2,
        )

        spans = self.get_spans()
        assert spans[0].service == "aws.sqs"
        assert spans[0].name == "sqs.command"
        assert spans[1].service == "aws.sqs"
        assert spans[1].name == "sqs.command"
        assert spans[2].service == "aws.sqs"
        assert spans[2].name == "sqs.command"

    @mock_sqs
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_sqs_client_v1(self):
        self.sqs_client.send_message(QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world")
        self.sqs_client.send_message_batch(
            QueueUrl=self.sqs_test_queue["QueueUrl"], Entries=[{"Id": "1", "MessageBody": "hello"}]
        )
        self.sqs_client.receive_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"],
            MessageAttributeNames=["_datadog"],
            WaitTimeSeconds=2,
        )

        spans = self.get_spans()
        assert spans[0].service == "mysvc"
        assert spans[0].name == "aws.sqs.send"
        assert spans[1].service == "mysvc"
        assert spans[1].name == "aws.sqs.send"
        assert spans[2].service == "mysvc"
        assert spans[2].name == "aws.sqs.receive"

    @mock_sqs
    @TracerTestCase.run_in_subprocess(env_overrides=dict())
    def test_schematized_unspecified_service_sqs_client_default(self):
        self.sqs_client.send_message(QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world")
        self.sqs_client.send_message_batch(
            QueueUrl=self.sqs_test_queue["QueueUrl"], Entries=[{"Id": "1", "MessageBody": "hello"}]
        )
        self.sqs_client.receive_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"],
            MessageAttributeNames=["_datadog"],
            WaitTimeSeconds=2,
        )

        spans = self.get_spans()
        assert spans[0].service == "aws.sqs"
        assert spans[0].name == "sqs.command"
        assert spans[1].service == "aws.sqs"
        assert spans[1].name == "sqs.command"
        assert spans[2].service == "aws.sqs"
        assert spans[2].name == "sqs.command"

    @mock_sqs
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_unspecified_service_sqs_client_v0(self):
        self.sqs_client.send_message(QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world")
        self.sqs_client.send_message_batch(
            QueueUrl=self.sqs_test_queue["QueueUrl"], Entries=[{"Id": "1", "MessageBody": "hello"}]
        )
        self.sqs_client.receive_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"],
            MessageAttributeNames=["_datadog"],
            WaitTimeSeconds=2,
        )

        spans = self.get_spans()
        assert spans[0].service == "aws.sqs"
        assert spans[0].name == "sqs.command"
        assert spans[1].service == "aws.sqs"
        assert spans[1].name == "sqs.command"
        assert spans[2].service == "aws.sqs"
        assert spans[2].name == "sqs.command"

    @mock_sqs
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_unspecified_service_sqs_client_v1(self):
        self.sqs_client.send_message(QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world")
        self.sqs_client.send_message_batch(
            QueueUrl=self.sqs_test_queue["QueueUrl"], Entries=[{"Id": "1", "MessageBody": "hello"}]
        )
        self.sqs_client.receive_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"],
            MessageAttributeNames=["_datadog"],
            WaitTimeSeconds=2,
        )

        spans = self.get_spans()
        assert spans[0].service == DEFAULT_SPAN_SERVICE_NAME
        assert spans[1].name == "aws.sqs.send"
        assert spans[1].service == DEFAULT_SPAN_SERVICE_NAME
        assert spans[1].name == "aws.sqs.send"
        assert spans[2].service == DEFAULT_SPAN_SERVICE_NAME
        assert spans[2].name == "aws.sqs.receive"

    @mock_stepfunctions
    @pytest.mark.xfail(reason="Failed to start or connect to state machine")
    def test_stepfunctions_send_start_execution_trace_injection(self):
        sf = self.session.create_client("stepfunctions", region_name="us-west-2", endpoint_url="http://localhost:4566")
        sf.create_state_machine(
            name="lincoln",
            definition='{"StartAt": "HelloWorld","States": {"HelloWorld": {"Type": "Pass","End": true}}}',
            roleArn="arn:aws:iam::012345678901:role/DummyRole",
        )
        start_execution_dict = {
            "stateMachineArn": "arn:aws:states:us-west-2:000000000000:stateMachine:lincoln",
            "input": '{"baz": 1}',
        }
        sf.start_execution(**start_execution_dict)
        # I've tried to find a way to make Moto show me the input to the execution, but can't get that to work.
        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert span.name == "states.command"  # This confirms our patch is working
        start_span = next(s for s in spans if s.get_tag("aws.operation") == "StartExecution")
        assert start_span.get_tag("aws.step_functions.state_machine.arn") == start_execution_dict["stateMachineArn"]
        sf.delete_state_machine(stateMachineArn="arn:aws:states:us-west-2:000000000000:stateMachine:lincoln")

    @mock_stepfunctions
    @pytest.mark.xfail(reason="Failed to start or connect to state machine")
    def test_stepfunctions_send_start_execution_trace_injection_with_array_input(self):
        sf = self.session.create_client("stepfunctions", region_name="us-west-2", endpoint_url="http://localhost:4566")
        sf.create_state_machine(
            name="miller",
            definition='{"StartAt": "HelloWorld","States": {"HelloWorld": {"Type": "Pass","End": true}}}',
            roleArn="arn:aws:iam::012345678901:role/DummyRole",
        )
        sf.start_execution(
            stateMachineArn="arn:aws:states:us-west-2:000000000000:stateMachine:miller", input='["one", "two", "three"]'
        )
        # I've tried to find a way to make Moto show me the input to the execution, but can't get that to work.
        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert span.name == "states.command"  # This confirms our patch is working
        sf.delete_state_machine(stateMachineArn="arn:aws:states:us-west-2:000000000000:stateMachine:miller")

    @mock_stepfunctions
    @pytest.mark.xfail(reason="Failed to start or connect to state machine")
    def test_stepfunctions_send_start_execution_trace_injection_with_true_input(self):
        sf = self.session.create_client("stepfunctions", region_name="us-west-2", endpoint_url="http://localhost:4566")
        sf.create_state_machine(
            name="hobart",
            definition='{"StartAt": "HelloWorld","States": {"HelloWorld": {"Type": "Pass","End": true}}}',
            roleArn="arn:aws:iam::012345678901:role/DummyRole",
        )
        sf.start_execution(stateMachineArn="arn:aws:states:us-west-2:000000000000:stateMachine:hobart", input="true")
        # I've tried to find a way to make Moto show me the input to the execution, but can't get that to work.
        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert span.name == "states.command"  # This confirms our patch is working
        sf.delete_state_machine(stateMachineArn="arn:aws:states:us-west-2:000000000000:stateMachine:hobart")

    def _test_kinesis_client(self):
        client = self.session.create_client("kinesis", region_name="us-east-1")
        stream_name = "test"
        client.create_stream(StreamName=stream_name, ShardCount=1)

        partition_key = "1234"
        data = [
            {"Data": json.dumps({"Hello": "World"}), "PartitionKey": partition_key},
            {"Data": json.dumps({"foo": "bar"}), "PartitionKey": partition_key},
        ]
        client.put_records(StreamName=stream_name, Records=data)

        spans = self.get_spans()
        assert len(spans) == 2
        # First span is CreateStream, second is PutRecords
        create_span = spans[0]
        span = spans[1]
        assert create_span.get_tag("aws.operation") == "CreateStream"
        assert create_span.resource == "kinesis.createstream"
        assert create_span.parent_id is None  # root span
        assert span.get_tag("aws.operation") == "PutRecords"
        assert span.parent_id is None  # root span (sibling, not child)
        assert span.get_tag("aws.region") == "us-east-1"
        assert span.get_tag("region") == "us-east-1"
        assert span.get_tag("aws.operation") == "PutRecords"
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.kinesis"
        assert span.resource == "kinesis.putrecords"
        return span

    @mock_kinesis
    def test_kinesis_client_all_params_tagged(self):
        with self.override_config("botocore", dict(tag_no_params=False)):
            span = self._test_kinesis_client()
            assert span.get_tag("region") == "us-east-1"
            assert span.get_tag("aws_service") == "kinesis"
            assert span.get_tag("streamname") == "test"

    @mock_kinesis
    def test_kinesis_client(self):
        span = self._test_kinesis_client()
        assert span.get_tag("aws.kinesis.stream_name") == "test"
        assert span.get_tag("streamname") == "test"
        # PutRecords was called without StreamARN
        assert span.get_tag("aws.stream.arn") is None

    @mock_kinesis
    def test_kinesis_client_stream_arn(self):
        client = self.session.create_client("kinesis", region_name="us-east-1")
        stream_name = "kinesis_stream_arn"
        _, stream_arn = self._kinesis_create_stream(client, stream_name)
        self.reset()

        client.put_records(
            StreamName=stream_name,
            Records=[{"Data": json.dumps({"Hello": "World"}), "PartitionKey": "1234"}],
            StreamARN=stream_arn,
        )

        span = self._kinesis_assert_spans()
        assert span.get_tag("aws.operation") == "PutRecords"
        assert span.get_tag("aws.stream.arn") == stream_arn
        assert span.get_tag("aws.kinesis.stream_name") == stream_name

        client.delete_stream(StreamName=stream_name)

    @mock_kinesis
    def test_kinesis_client_stream_arn_no_params(self):
        client = self.session.create_client("kinesis", region_name="us-east-1")
        stream_name = "kinesis_stream_arn_no_params"
        _, stream_arn = self._kinesis_create_stream(client, stream_name)
        self.reset()

        with self.override_config("botocore", dict(tag_no_params=True)):
            client.put_records(
                StreamName=stream_name,
                Records=[{"Data": json.dumps({"Hello": "World"}), "PartitionKey": "1234"}],
                StreamARN=stream_arn,
            )

        span = self._kinesis_assert_spans()
        assert span.get_tag("aws.stream.arn") is None

        client.delete_stream(StreamName=stream_name)

    @mock_kinesis
    def test_kinesis_client_no_params(self):
        with self.override_config("botocore", dict(tag_no_params=True)):
            span = self._test_kinesis_client()
            assert span.get_tag("aws.kinesis.stream_name") is None
            assert span.get_tag("streamname") is None
            assert span.get_tag("params.Records") is None

    @mock_kinesis
    def test_kinesis_client_all_params(self):
        with self.override_config("botocore", dict(tag_no_params=True)):
            span = self._test_kinesis_client()
            assert span.get_tag("params.Records") is None
            assert span.get_tag("params.Data") is None
            assert span.get_tag("params.MessageBody") is None

    @mock_kinesis
    def test_kinesis_distributed_tracing_on(self):
        with self.override_config("botocore", dict(distributed_tracing=True, propagation_enabled=True)):
            # dict -> json string
            data = json.dumps({"json": "string"})

            self._test_kinesis_put_record_trace_injection("json_string", data)

            spans = self.get_spans()
            assert spans

            for span in spans:
                if span.get_tag("aws.operation") == "PutRecord":
                    produce_span = span
                elif span.get_tag("aws.operation") == "GetRecords":
                    consume_span = span

            assert consume_span.parent_id == produce_span.span_id
            assert consume_span.trace_id == produce_span.trace_id

    @mock_kinesis
    def test_unpatch(self):
        kinesis = self.session.create_client("kinesis", region_name="us-east-1")

        unpatch()

        kinesis.list_streams()
        spans = self.get_spans()
        assert not spans, spans

    @mock_sqs
    def test_double_patch(self):
        patch()
        patch()

        self.sqs_client.list_queues()

        spans = self.get_spans()
        assert spans
        assert len(spans) == 1

    @mock_lambda
    def test_lambda_client(self):
        # DEV: No lambda params tagged so we only check no ClientContext
        lamb = self.session.create_client("lambda", region_name="us-west-2")

        lamb.list_functions()

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.get_tag("aws.region") == "us-west-2"
        assert span.get_tag("region") == "us-west-2"
        assert span.get_tag("aws.operation") == "ListFunctions"
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.lambda"
        assert span.resource == "lambda.listfunctions"
        assert span.get_tag("params.ClientContext") is None

    @mock_lambda
    def test_lambda_invoke_distributed_tracing_off(self):
        with self.override_config("botocore", dict(distributed_tracing=False)):
            lamb = self.session.create_client("lambda", region_name="us-west-2", endpoint_url="http://localhost:4566")
            lamb.create_function(
                FunctionName="ironmaiden",
                Runtime="python3.8",
                Role="test-iam-role",
                Handler="lambda_function.lambda_handler",
                Code={
                    "ZipFile": get_zip_lambda(),
                },
                Publish=True,
                Timeout=30,
                MemorySize=128,
            )

            lamb.invoke(
                FunctionName="ironmaiden",
                Payload=json.dumps({}),
            )

            spans = self.get_spans()
            assert len(spans) == 2
            # First span is CreateFunction, second is Invoke
            create_span = spans[0]
            span = spans[1]
            assert create_span.get_tag("aws.operation") == "CreateFunction"
            assert create_span.resource == "lambda.createfunction"
            assert span.get_tag("aws.region") == "us-west-2"
            assert span.get_tag("region") == "us-west-2"
            assert span.get_tag("aws.operation") == "Invoke"
            assert span.get_tag("component") == "botocore"
            assert span.get_tag("span.kind"), "client"
            assert_is_measured(span)
            assert_span_http_status_code(span, 200)
            assert span.service == "aws.lambda"
            assert span.resource == "lambda.invoke"
            assert span.get_tag("params.ClientContext") is None
            lamb.delete_function(FunctionName="ironmaiden")

    @mock_lambda
    def test_lambda_invoke_bad_context_client(self):
        lamb = self.session.create_client("lambda", region_name="us-west-2", endpoint_url="http://localhost:4566")
        lamb.create_function(
            FunctionName="black-sabbath",
            Runtime="python3.8",
            Role="test-iam-role",
            Handler="lambda_function.lambda_handler",
            Code={
                "ZipFile": get_zip_lambda(),
            },
            Publish=True,
            Timeout=30,
            MemorySize=128,
        )

        lamb.invoke(
            FunctionName="black-sabbath",
            ClientContext="bad_client_context",
            Payload=json.dumps({}),
        )

        spans = self.get_spans()
        assert len(spans) == 2
        # First span is CreateFunction, second is Invoke
        create_span = spans[0]
        span = spans[1]
        assert create_span.get_tag("aws.operation") == "CreateFunction"
        assert create_span.resource == "lambda.createfunction"
        assert span.get_tag("aws.region") == "us-west-2"
        assert span.get_tag("region") == "us-west-2"
        assert span.get_tag("aws.operation") == "Invoke"
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_is_measured(span)
        lamb.delete_function(FunctionName="black-sabbath")

    @mock_lambda
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_schematized_lambda_client_default(self):
        # DEV: No lambda params tagged so we only check no ClientContext
        lamb = self.session.create_client("lambda", region_name="us-west-2", endpoint_url="http://localhost:4566")

        with self._unique_lambda_function(lamb) as function_name:
            lamb.invoke(
                FunctionName=function_name,
                Payload=json.dumps({}),
            )

        spans = self.get_spans()
        assert spans[0].service == "aws.lambda"
        assert spans[0].name == "lambda.command"
        assert spans[1].service == "aws.lambda"
        assert spans[1].name == "lambda.command"

    @mock_lambda
    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(
            DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0", endpoint_url="http://localhost:4566"
        )
    )
    def test_schematized_lambda_client_v0(self):
        # DEV: No lambda params tagged so we only check no ClientContext
        lamb = self.session.create_client("lambda", region_name="us-west-2", endpoint_url="http://localhost:4566")

        with self._unique_lambda_function(lamb) as function_name:
            lamb.invoke(
                FunctionName=function_name,
                Payload=json.dumps({}),
            )

        spans = self.get_spans()
        assert spans[0].service == "aws.lambda"
        assert spans[0].name == "lambda.command"
        assert spans[1].service == "aws.lambda"
        assert spans[1].name == "lambda.command"

    @mock_lambda
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_lambda_client_v1(self):
        # DEV: No lambda params tagged so we only check no ClientContext
        lamb = self.session.create_client("lambda", region_name="us-west-2", endpoint_url="http://localhost:4566")

        with self._unique_lambda_function(lamb) as function_name:
            lamb.invoke(
                FunctionName=function_name,
                Payload=json.dumps({}),
            )

        spans = self.get_spans()
        assert spans[0].service == "mysvc"
        assert spans[0].name == "aws.lambda.request"
        assert spans[1].service == "mysvc"
        assert spans[1].name == "aws.lambda.invoke"

    @mock_lambda
    @TracerTestCase.run_in_subprocess(env_overrides=dict())
    def test_schematized_unspecified_service_lambda_client_default(self):
        # DEV: No lambda params tagged so we only check no ClientContext
        lamb = self.session.create_client("lambda", region_name="us-west-2", endpoint_url="http://localhost:4566")

        with self._unique_lambda_function(lamb) as function_name:
            lamb.invoke(
                FunctionName=function_name,
                Payload=json.dumps({}),
            )

        spans = self.get_spans()
        assert spans[0].service == "aws.lambda"
        assert spans[0].name == "lambda.command"
        assert spans[1].service == "aws.lambda"
        assert spans[1].name == "lambda.command"

    @mock_lambda
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_unspecified_service_lambda_client_v0(self):
        # DEV: No lambda params tagged so we only check no ClientContext
        lamb = self.session.create_client("lambda", region_name="us-west-2", endpoint_url="http://localhost:4566")

        with self._unique_lambda_function(lamb) as function_name:
            lamb.invoke(
                FunctionName=function_name,
                Payload=json.dumps({}),
            )

        spans = self.get_spans()
        assert spans[0].service == "aws.lambda"
        assert spans[0].name == "lambda.command"
        assert spans[1].service == "aws.lambda"
        assert spans[1].name == "lambda.command"

    @mock_lambda
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_unspecified_service_lambda_client_v1(self):
        # DEV: No lambda params tagged so we only check no ClientContext
        lamb = self.session.create_client("lambda", region_name="us-west-2", endpoint_url="http://localhost:4566")

        with self._unique_lambda_function(lamb) as function_name:
            lamb.invoke(
                FunctionName=function_name,
                Payload=json.dumps({}),
            )

        spans = self.get_spans()
        assert spans[0].service == DEFAULT_SPAN_SERVICE_NAME
        assert spans[0].name == "aws.lambda.request"
        assert spans[1].service == DEFAULT_SPAN_SERVICE_NAME
        assert spans[1].name == "aws.lambda.invoke"

    @mock_events
    @mock_sqs
    def test_eventbridge_single_entry_trace_injection(self):
        event_bus_name = "a-test-bus-single-entry"
        rule_name = "a-test-bus-single-entry-rule"
        bridge = self.session.create_client("events", region_name="us-east-1", endpoint_url="http://localhost:4566")
        bridge.create_event_bus(Name=event_bus_name)

        entries = [
            {
                "Source": "some-event-source",
                "DetailType": "some-event-detail-type",
                "Detail": json.dumps({"foo": "bar"}),
                "EventBusName": event_bus_name,
            }
        ]
        bridge.put_rule(
            Name=rule_name,
            EventBusName=event_bus_name,
            EventPattern="""{"source": [{"prefix": ""}]}""",
            State="ENABLED",
        )

        bridge.list_rules()
        queue_url = self.sqs_test_queue["QueueUrl"]
        bridge.put_targets(
            Rule=rule_name,
            Targets=[{"Id": "%s-target" % rule_name, "Arn": "arn:aws:sqs:us-east-1:000000000000:Test"}],
        )
        self.reset()  # Clear spans from setup operations

        bridge.put_events(Entries=entries)

        messages = self.sqs_client.receive_message(QueueUrl=queue_url, WaitTimeSeconds=2)

        bridge.delete_event_bus(Name=event_bus_name)

        spans = self.get_spans()
        assert spans
        assert len(spans) == 3
        assert spans[0].resource == "events.putevents"
        assert spans[1].resource == "sqs.receivemessage"
        assert spans[2].resource == "events.deleteeventbus"
        span = spans[0]
        str_entries = span.get_tag("params.Entries")
        delete_bus_span = spans[2]
        assert delete_bus_span.get_tag("rulename") == event_bus_name
        assert delete_bus_span.get_tag("aws_service") == "events"
        assert delete_bus_span.get_tag("region") == "us-east-1"
        assert str_entries is None

        message = messages["Messages"][0]
        body = message.get("Body")
        assert body is not None
        # body_obj = ast.literal_eval(body)
        body_obj = json.loads(body)
        detail = body_obj.get("detail")
        headers = detail.get("_datadog")
        assert headers is not None
        assert get_128_bit_trace_id_from_headers(headers) == span.trace_id
        assert headers[HTTP_HEADER_PARENT_ID] == str(span.span_id)
        assert PROPAGATION_KEY_BASE_64 not in headers

    @mock_events
    @mock_sqs
    def test_eventbridge_multiple_entries_trace_injection(self):
        event_bus_name = "a-test-bus-multiple-entries"
        rule_name = "a-test-bus-multiple-entries-rule"
        bridge = self.session.create_client("events", region_name="us-east-1", endpoint_url="http://localhost:4566")
        bridge.create_event_bus(Name=event_bus_name)

        entries = [
            {
                "Source": "another-event-source",
                "DetailType": "a-different-event-detail-type",
                "Detail": json.dumps({"abc": "xyz"}),
                "EventBusName": event_bus_name,
            },
            {
                "Source": "some-event-source",
                "DetailType": "some-event-detail-type",
                "Detail": json.dumps({"foo": "bar"}),
                "EventBusName": event_bus_name,
            },
        ]
        bridge.put_rule(
            Name=rule_name,
            EventBusName=event_bus_name,
            EventPattern="""{"source": [{"prefix": ""}]}""",
            State="ENABLED",
        )

        bridge.list_rules()
        queue_url = self.sqs_test_queue["QueueUrl"]
        bridge.put_targets(
            Rule=rule_name,
            Targets=[{"Id": "%s-target" % rule_name, "Arn": "arn:aws:sqs:us-east-1:000000000000:Test"}],
        )
        self.reset()  # Clear spans from setup operations

        bridge.put_events(Entries=entries)

        messages = self.sqs_client.receive_message(QueueUrl=queue_url, WaitTimeSeconds=2)

        bridge.delete_event_bus(Name=event_bus_name)

        spans = self.get_spans()
        assert spans
        assert len(spans) == 3
        assert spans[0].resource == "events.putevents"
        assert spans[1].resource == "sqs.receivemessage"
        assert spans[2].resource == "events.deleteeventbus"
        span = spans[0]
        str_entries = span.get_tag("params.Entries")
        assert str_entries is None

        message = messages["Messages"][0]
        body = message.get("Body")
        assert body is not None
        body_obj = json.loads(body)
        detail = body_obj.get("detail")
        headers = detail.get("_datadog")
        assert headers is not None
        assert get_128_bit_trace_id_from_headers(headers) == span.trace_id
        assert headers[HTTP_HEADER_PARENT_ID] == str(span.span_id)
        assert PROPAGATION_KEY_BASE_64 not in headers

        # the following doesn't work due to an issue in moto/localstack where
        # an SQS message is generated per put_events rather than per event sent

        # message = messages["Messages"][1]
        # body = message.get("Body")
        # assert body is not None
        # body_obj = json.loads(body)
        # detail = body_obj.get("detail")
        # headers = detail.get("_datadog")
        # assert headers is not None
        # assert get_128_bit_trace_id_from_headers(headers) == span.trace_id
        # assert headers[HTTP_HEADER_PARENT_ID] == str(span.span_id)

    @mock_kms
    def test_kms_client(self):
        kms = self.session.create_client("kms", region_name="us-east-1")

        kms.list_keys(Limit=21)

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.get_tag("aws.region") == "us-east-1"
        assert span.get_tag("region") == "us-east-1"
        assert span.get_tag("aws.operation") == "ListKeys"
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.kms"
        assert span.resource == "kms.listkeys"

        # checking for protection on sts against security leak
        assert span.get_tag("params") is None

    @mock_kms
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_schematized_kms_client_default(self):
        kms = self.session.create_client("kms", region_name="us-east-1")

        kms.list_keys(Limit=21)

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.service == "aws.kms"
        assert span.name == "kms.command"

    @mock_kms
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_kms_client_v0(self):
        kms = self.session.create_client("kms", region_name="us-east-1")

        kms.list_keys(Limit=21)

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.service == "aws.kms"
        assert span.name == "kms.command"

    @mock_kms
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_kms_client_v1(self):
        kms = self.session.create_client("kms", region_name="us-east-1")

        kms.list_keys(Limit=21)

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.service == "mysvc"
        assert span.name == "aws.kms.request"

    @mock_kms
    @TracerTestCase.run_in_subprocess(env_overrides=dict())
    def test_schematized_unspecified_service_kms_client_default(self):
        kms = self.session.create_client("kms", region_name="us-east-1")

        kms.list_keys(Limit=21)

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.service == "aws.kms"
        assert span.name == "kms.command"

    @mock_kms
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_unspecified_service_kms_client_v0(self):
        kms = self.session.create_client("kms", region_name="us-east-1")

        kms.list_keys(Limit=21)

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.service == "aws.kms"
        assert span.name == "kms.command"

    @mock_kms
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_unspecified_service_kms_client_v1(self):
        kms = self.session.create_client("kms", region_name="us-east-1")

        kms.list_keys(Limit=21)

        spans = self.get_spans()
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert span.service == DEFAULT_SPAN_SERVICE_NAME
        assert span.name == "aws.kms.request"

    @unittest.skipIf(BOTOCORE_VERSION < (1, 9, 0), "Skipping for older versions of botocore without Stubber")
    def test_stubber_no_response_metadata(self):
        """When no ResponseMetadata key is provided in the response"""
        from botocore.stub import Stubber

        response = {
            "Owner": {"ID": "foo", "DisplayName": "bar"},
            "Buckets": [{"CreationDate": datetime.datetime(2016, 1, 20, 22, 9), "Name": "baz"}],
        }

        s3 = self.session.create_client("s3", aws_access_key_id="foo", aws_secret_access_key="bar")
        with Stubber(s3) as stubber:
            stubber.add_response("list_buckets", response, {})
            service_response = s3.list_buckets()
            assert service_response == response

    @mock_firehose
    def test_firehose_no_records_arg(self):
        firehose = self.session.create_client("firehose", region_name="us-west-2")

        stream_name = "test-stream"
        account_id = "test-account"

        firehose.create_delivery_stream(
            DeliveryStreamName=stream_name,
            RedshiftDestinationConfiguration={
                "RoleARN": f"arn:aws:iam::{account_id}:role/firehose_delivery_role",
                "ClusterJDBCURL": "jdbc:redshift://host.amazonaws.com:5439/database",
                "CopyCommand": {
                    "DataTableName": "outputTable",
                    "CopyOptions": "CSV DELIMITER ',' NULL '\\0'",
                },
                "Username": "username",
                "Password": "password",
                "S3Configuration": {
                    "RoleARN": f"arn:aws:iam::{account_id}:role/firehose_delivery_role",
                    "BucketARN": "arn:aws:s3:::kinesis-test",
                    "Prefix": "myFolder/",
                    "BufferingHints": {"SizeInMBs": 123, "IntervalInSeconds": 124},
                    "CompressionFormat": "UNCOMPRESSED",
                },
            },
        )

        firehose.put_record_batch(
            DeliveryStreamName=stream_name,
            Records=[{"Data": "some data"}],
        )

        spans = self.get_spans()

        assert spans
        assert len(spans) == 2
        assert all(span.name == "firehose.command" for span in spans)

        delivery_stream_span, put_record_batch_span = spans
        assert delivery_stream_span.get_tag("aws.operation") == "CreateDeliveryStream"
        assert put_record_batch_span.get_tag("aws.operation") == "PutRecordBatch"
        assert put_record_batch_span.get_tag("params.Records") is None

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_BOTOCORE_DISTRIBUTED_TRACING="true"))
    def test_distributed_tracing_env_override(self):
        assert config.botocore.distributed_tracing is True

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_BOTOCORE_DISTRIBUTED_TRACING="false"))
    def test_distributed_tracing_env_override_false(self):
        assert config.botocore.distributed_tracing is False

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(
            DD_TRACE_AWS_SDK_KINESIS_ENABLED="false",
            DD_TRACE_AWS_SDK_EVENTBRIDGE_ENABLED="0",
            DD_TRACE_AWS_SDK_SQS_ENABLED="true",
        )
    )
    def test_service_enabled_env_override(self):
        assert config.botocore.disabled_services == {"kinesis", "events"}

    @mock_sqs
    def test_disabled_service_creates_no_span_and_no_injection(self):
        with self.override_config("botocore", dict(propagation_enabled=True, disabled_services={"sqs"})):
            self.sqs_client.send_message(QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world")
            response = self.sqs_client.receive_message(
                QueueUrl=self.sqs_test_queue["QueueUrl"], MessageAttributeNames=["_datadog"], WaitTimeSeconds=2
            )
            assert not [s for s in self.get_spans() if s.get_tag("aws.operation") in ("SendMessage", "ReceiveMessage")]
            assert "MessageAttributes" not in response["Messages"][0]

    @mock_sqs
    def test_disabled_service_removes_before_sign_handler_and_skips_internal_spans(self):
        with self.override_config("botocore", dict(instrument_internals=True)):
            self.sqs_client.send_message(QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="one")
            assert self.sqs_client._dd_before_sign_registered is True
            self.reset()

        with self.override_config("botocore", dict(instrument_internals=True, disabled_services={"sqs"})):
            self.sqs_client.send_message(QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="two")
            assert self.sqs_client._dd_before_sign_registered is False
            assert not [s for s in self.get_spans() if s.name == "botocore.parsers.parse"]

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_BOTOCORE_PROPAGATION_ENABLED="true"))
    def test_propagation_enabled_env_override(self):
        assert config.botocore.propagation_enabled is True

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_BOTOCORE_PROPAGATION_ENABLED="false"))
    def test_propagation_enabled_env_override_false(self):
        assert config.botocore.propagation_enabled is False

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_BOTOCORE_INVOKE_WITH_LEGACY_CONTEXT="true"))
    def test_invoke_legacy_context_env_override(self):
        assert config.botocore.invoke_with_legacy_context is True

    def _test_sns(self, use_default_tracer=False):
        sns = self.session.create_client("sns", region_name="us-east-1", endpoint_url="http://localhost:4566")

        topic = sns.create_topic(Name="testTopic")

        topic_arn = topic["TopicArn"]
        sqs_url = self.sqs_test_queue["QueueUrl"]
        url_parts = sqs_url.split("/")
        sqs_arn = "arn:aws:sqs:{}:{}:{}".format("us-east-1", url_parts[-2], url_parts[-1])
        sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=sqs_arn)
        self.reset()  # Clear spans from setup operations (create_topic, subscribe)

        sns.publish(TopicArn=topic_arn, Message="test")
        spans = self.get_spans()

        # get SNS messages via SQS
        _ = self.sqs_client.receive_message(QueueUrl=self.sqs_test_queue["QueueUrl"], WaitTimeSeconds=2)

        # clean up resources
        sns.delete_topic(TopicArn=topic_arn)

        # check if the appropriate span was generated (SNS publish span only, urllib3 is filtered)
        assert len(spans) == 1, f"Expected 1 span, found {len(spans)}"
        return spans[0]

    @mock_sns
    @mock_sqs
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_schematized_sns_client_default(self):
        span = self._test_sns(use_default_tracer=True)
        assert span.service == "aws.sns"
        assert span.name == "sns.command"

    @mock_sns
    @mock_sqs
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_sns_client_v0(self):
        span = self._test_sns(use_default_tracer=True)
        assert span.service == "aws.sns"
        assert span.name == "sns.command"

    @mock_sns
    @mock_sqs
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_sns_client_v1(self):
        span = self._test_sns(use_default_tracer=True)
        assert span.service == "mysvc"
        assert span.name == "aws.sns.send", span.name

    @mock_sns
    @mock_sqs
    @TracerTestCase.run_in_subprocess(env_overrides=dict())
    def test_schematized_unspecified_service_sns_client_default(self):
        span = self._test_sns(use_default_tracer=True)
        assert span.service == "aws.sns"
        assert span.name == "sns.command"

    @mock_sns
    @mock_sqs
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_unspecified_service_sns_client_v0(self):
        span = self._test_sns(use_default_tracer=True)
        assert span.service == "aws.sns"
        assert span.name == "sns.command"

    @mock_sns
    @mock_sqs
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_unspecified_service_sns_client_v1(self):
        span = self._test_sns(use_default_tracer=True)
        assert span.service == DEFAULT_SPAN_SERVICE_NAME
        assert span.name == "aws.sns.send"

    @mock_sns
    @mock_sqs
    def test_sns_all_params_tagged(self):
        with self.override_config("botocore", dict(tag_no_params=False)):
            span = self._test_sns()
            assert span.get_tag("region") == "us-east-1"
            assert span.get_tag("topicname") == "testTopic"
            assert span.get_tag("aws_service") == "sns"

    @mock_sns
    @mock_sqs
    def test_sns(self):
        span = self._test_sns()
        assert span.get_tag("aws.sns.topic_arn") == "arn:aws:sns:us-east-1:000000000000:testTopic"

    @mock_sns
    @mock_sqs
    def test_sns_no_resource_identifier_tags(self):
        # SNS only reports the topic ARN; the SQS and Kinesis identifiers must not leak onto SNS spans
        span = self._test_sns()
        assert span.get_tag("aws.sqs.queue.url") is None
        assert span.get_tag("aws.stream.arn") is None
        assert span.get_tag("aws.step_functions.state_machine.arn") is None

    @mock_sns
    @mock_sqs
    def test_sns_no_params(self):
        with self.override_config("botocore", dict(tag_no_params=True)):
            span = self._test_sns()
            assert span.get_tag("aws.sns.topic_arn") is None

    @mock_sns
    @mock_sqs
    def test_sns_send_message_trace_injection_with_no_message_attributes(self):
        # TODO: Move away from inspecting MessageAttributes using span tag
        sns = self.session.create_client("sns", region_name="us-east-1", endpoint_url="http://localhost:4566")

        topic = sns.create_topic(Name="testTopic")

        topic_arn = topic["TopicArn"]
        sqs_url = self.sqs_test_queue["QueueUrl"]
        url_parts = sqs_url.split("/")
        sqs_arn = "arn:aws:sqs:{}:{}:{}".format("us-east-1", url_parts[-2], url_parts[-1])
        sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=sqs_arn)
        self.reset()  # Clear spans from setup operations

        sns.publish(TopicArn=topic_arn, Message="test")
        spans = self.get_spans()

        # get SNS messages via SQS
        response = self.sqs_client.receive_message(QueueUrl=self.sqs_test_queue["QueueUrl"], WaitTimeSeconds=2)

        # clean up resources
        sns.delete_topic(TopicArn=topic_arn)

        # check if the appropriate span was generated
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert spans[0].resource == "sns.publish"
        assert span.get_tag("aws.region") == "us-east-1"
        assert span.get_tag("region") == "us-east-1"
        assert span.get_tag("aws.operation") == "Publish"
        assert span.get_tag("params.MessageBody") is None
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.sns"
        assert span.resource == "sns.publish"
        trace_json = span.get_tag("params.MessageAttributes._datadog.StringValue")
        assert trace_json is None

        # receive message using SQS and ensure headers are present
        assert len(response["Messages"]) == 1
        msg = response["Messages"][0]
        assert msg is not None
        msg_body = json.loads(msg["Body"])
        msg_str = msg_body["Message"]
        assert msg_str == "test"
        msg_attr = msg_body["MessageAttributes"]
        assert msg_attr.get("_datadog") is not None
        assert msg_attr["_datadog"]["Type"] == "Binary"
        datadog_value_decoded = base64.b64decode(msg_attr["_datadog"]["Value"])
        headers = json.loads(datadog_value_decoded.decode())
        assert headers is not None
        assert get_128_bit_trace_id_from_headers(headers) == span.trace_id
        assert headers[HTTP_HEADER_PARENT_ID] == str(span.span_id)

    @mock_sns
    @mock_sqs
    def test_sns_send_message_trace_injection_with_message_attributes(self):
        # TODO: Move away from inspecting MessageAttributes using span tag
        region = "us-east-1"
        sns = self.session.create_client("sns", region_name=region, endpoint_url="http://localhost:4566")

        topic = sns.create_topic(Name="testTopic")

        topic_arn = topic["TopicArn"]
        sqs_url = self.sqs_test_queue["QueueUrl"]
        url_parts = sqs_url.split("/")
        sqs_arn = f"arn:aws:sqs:{region}:{url_parts[-2]}:{url_parts[-1]}"
        sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=sqs_arn)
        self.reset()  # Clear spans from setup operations

        message_attributes = {
            "one": {"DataType": "String", "StringValue": "one"},
            "two": {"DataType": "String", "StringValue": "two"},
            "three": {"DataType": "String", "StringValue": "three"},
            "four": {"DataType": "String", "StringValue": "four"},
            "five": {"DataType": "String", "StringValue": "five"},
            "six": {"DataType": "String", "StringValue": "six"},
            "seven": {"DataType": "String", "StringValue": "seven"},
            "eight": {"DataType": "String", "StringValue": "eight"},
            "nine": {"DataType": "String", "StringValue": "nine"},
        }

        sns.publish(TopicArn=topic_arn, Message="test", MessageAttributes=message_attributes)
        spans = self.get_spans()

        # get SNS messages via SQS
        response = self.sqs_client.receive_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"],
            MessageAttributeNames=["_datadog"],
            WaitTimeSeconds=2,
        )

        # clean up resources
        sns.delete_topic(TopicArn=topic_arn)

        # check if the appropriate span was generated
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert spans[0].resource == "sns.publish"
        assert span.get_tag("aws.region") == "us-east-1"
        assert span.get_tag("region") == "us-east-1"
        assert span.get_tag("aws.operation") == "Publish"
        assert span.get_tag("params.MessageBody") is None
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.sns"
        assert span.resource == "sns.publish"
        trace_json = span.get_tag("params.MessageAttributes._datadog.StringValue")
        assert trace_json is None

        # receive message using SQS and ensure headers are present
        assert len(response["Messages"]) == 1
        msg = response["Messages"][0]
        assert msg is not None
        msg_body = json.loads(msg["Body"])
        msg_str = msg_body["Message"]
        assert msg_str == "test"
        msg_attr = msg_body["MessageAttributes"]
        assert msg_attr.get("_datadog") is not None
        assert msg_attr["_datadog"]["Type"] == "Binary"
        datadog_value_decoded = base64.b64decode(msg_attr["_datadog"]["Value"])
        headers = json.loads(datadog_value_decoded.decode())
        assert headers is not None
        assert get_128_bit_trace_id_from_headers(headers) == span.trace_id
        assert headers[HTTP_HEADER_PARENT_ID] == str(span.span_id)

    @mock_sns
    @mock_sqs
    def test_sns_send_message_trace_injection_with_max_message_attributes(self):
        # TODO: Move away from inspecting MessageAttributes using span tag
        region = "us-east-1"
        sns = self.session.create_client("sns", region_name=region, endpoint_url="http://localhost:4566")

        topic = sns.create_topic(Name="testTopic")

        topic_arn = topic["TopicArn"]
        sqs_url = self.sqs_test_queue["QueueUrl"]
        url_parts = sqs_url.split("/")
        sqs_arn = f"arn:aws:sqs:{region}:{url_parts[-2]}:{url_parts[-1]}"
        sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=sqs_arn)
        self.reset()  # Clear spans from setup operations

        message_attributes = {
            "one": {"DataType": "String", "StringValue": "one"},
            "two": {"DataType": "String", "StringValue": "two"},
            "three": {"DataType": "String", "StringValue": "three"},
            "four": {"DataType": "String", "StringValue": "four"},
            "five": {"DataType": "String", "StringValue": "five"},
            "six": {"DataType": "String", "StringValue": "six"},
            "seven": {"DataType": "String", "StringValue": "seven"},
            "eight": {"DataType": "String", "StringValue": "eight"},
            "nine": {"DataType": "String", "StringValue": "nine"},
            "ten": {"DataType": "String", "StringValue": "ten"},
        }

        sns.publish(TopicArn=topic_arn, Message="test", MessageAttributes=message_attributes)
        spans = self.get_spans()

        # get SNS messages via SQS
        response = self.sqs_client.receive_message(QueueUrl=self.sqs_test_queue["QueueUrl"], WaitTimeSeconds=2)

        # clean up resources
        sns.delete_topic(TopicArn=topic_arn)

        # check if the appropriate span was generated
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert spans[0].resource == "sns.publish"
        assert span.get_tag("aws.region") == "us-east-1"
        assert span.get_tag("region") == "us-east-1"
        assert span.get_tag("aws.operation") == "Publish"
        assert span.get_tag("params.MessageBody") is None
        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.sns"
        assert span.resource == "sns.publish"
        trace_json = span.get_tag("params.MessageAttributes._datadog.StringValue")
        assert trace_json is None

        # receive message using SQS and ensure headers are present
        assert len(response["Messages"]) == 1
        msg = response["Messages"][0]
        assert msg is not None
        msg_body = json.loads(msg["Body"])
        msg_str = msg_body["Message"]
        assert msg_str == "test"
        msg_attr = msg_body["MessageAttributes"]
        assert msg_attr.get("_datadog") is None

    @mock_sns
    @mock_sqs
    def test_sns_send_message_batch_trace_injection_with_no_message_attributes(self):
        with self.override_config("botocore", dict(distributed_tracing=True, propagation_enabled=True)):
            region = "us-east-1"
            sns = self.session.create_client("sns", region_name=region, endpoint_url="http://localhost:4566")

            topic = sns.create_topic(Name="testTopic")

            topic_arn = topic["TopicArn"]
            sqs_url = self.sqs_test_queue["QueueUrl"]
            url_parts = sqs_url.split("/")
            sqs_arn = f"arn:aws:sqs:{region}:{url_parts[-2]}:{url_parts[-1]}"
            sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=sqs_arn)
            self.reset()

            entries = [
                {
                    "Id": "1",
                    "Message": "ironmaiden",
                },
                {
                    "Id": "2",
                    "Message": "megadeth",
                },
            ]

            sns.publish_batch(TopicArn=topic_arn, PublishBatchRequestEntries=entries)

            # get SNS messages via SQS
            response = self.sqs_client.receive_message(
                QueueUrl=self.sqs_test_queue["QueueUrl"],
                MessageAttributeNames=["_datadog"],
                WaitTimeSeconds=2,
                MaxNumberOfMessages=2,
            )

            spans = self.get_spans()

            # check if the appropriate span was generated
            assert spans
            span = spans[0]
            assert len(spans) == 2
            assert spans[0].resource == "sns.publishbatch"
            assert spans[1].resource == "sqs.receivemessage"
            assert span.get_tag("aws.region") == region
            assert span.get_tag("region") == region
            assert span.get_tag("aws.operation") == "PublishBatch"
            assert span.get_tag("params.MessageBody") is None
            assert_is_measured(span)
            assert_span_http_status_code(span, 200)
            assert span.service == "aws.sns"
            assert span.resource == "sns.publishbatch"

            # receive messages using SQS and ensure headers are present
            assert len(response["Messages"]) == 2
            msg_1 = response["Messages"][0]
            assert msg_1 is not None

            msg_body = json.loads(msg_1["Body"])
            msg_str = msg_body["Message"]
            assert msg_str == "ironmaiden"
            msg_attr = msg_body["MessageAttributes"]
            assert msg_attr.get("_datadog") is not None
            headers = json.loads(base64.b64decode(msg_attr["_datadog"]["Value"]))
            assert headers is not None
            assert get_128_bit_trace_id_from_headers(headers) == span.trace_id
            assert headers[HTTP_HEADER_PARENT_ID] == str(span.span_id)

            msg_2 = response["Messages"][1]
            assert msg_2 is not None

            msg_body = json.loads(msg_2["Body"])
            msg_str = msg_body["Message"]
            assert msg_str == "megadeth"
            msg_attr = msg_body["MessageAttributes"]
            assert msg_attr.get("_datadog") is not None
            headers = json.loads(base64.b64decode(msg_attr["_datadog"]["Value"]))
            assert headers is not None
            assert get_128_bit_trace_id_from_headers(headers) == span.trace_id
            assert headers[HTTP_HEADER_PARENT_ID] == str(span.span_id)

            consume_span = spans[1]

            assert consume_span.get_tag("aws.operation") == "ReceiveMessage"

            assert consume_span.parent_id == span.span_id
            assert consume_span.trace_id == span.trace_id

            # clean up resources
            sns.delete_topic(TopicArn=topic_arn)

    @pytest.mark.skipif(
        PYTHON_VERSION_INFO < (3, 6),
        reason="Skipping for older py versions whose latest supported boto versions don't have sns.publish_batch",
    )
    @mock_sns
    @mock_sqs
    def test_sns_send_message_batch_trace_injection_with_message_attributes(self):
        region = "us-east-1"
        sns = self.session.create_client("sns", region_name=region, endpoint_url="http://localhost:4566")

        topic = sns.create_topic(Name="testTopic")

        topic_arn = topic["TopicArn"]
        sqs_url = self.sqs_test_queue["QueueUrl"]
        url_parts = sqs_url.split("/")
        sqs_arn = f"arn:aws:sqs:{region}:{url_parts[-2]}:{url_parts[-1]}"
        sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=sqs_arn)
        self.reset()  # Clear spans from setup operations

        message_attributes = {
            "one": {"DataType": "String", "StringValue": "one"},
            "two": {"DataType": "String", "StringValue": "two"},
            "three": {"DataType": "String", "StringValue": "three"},
            "four": {"DataType": "String", "StringValue": "four"},
            "five": {"DataType": "String", "StringValue": "five"},
            "six": {"DataType": "String", "StringValue": "six"},
            "seven": {"DataType": "String", "StringValue": "seven"},
            "eight": {"DataType": "String", "StringValue": "eight"},
            "nine": {"DataType": "String", "StringValue": "nine"},
        }
        entries = [
            {"Id": "1", "Message": "ironmaiden", "MessageAttributes": message_attributes},
            {"Id": "2", "Message": "megadeth", "MessageAttributes": message_attributes},
        ]
        sns.publish_batch(TopicArn=topic_arn, PublishBatchRequestEntries=entries)
        spans = self.get_spans()

        # get SNS messages via SQS
        response = self.sqs_client.receive_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"],
            MessageAttributeNames=["_datadog"],
            WaitTimeSeconds=2,
        )

        # clean up resources
        sns.delete_topic(TopicArn=topic_arn)

        # check if the appropriate span was generated
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert spans[0].resource == "sns.publishbatch"
        assert span.get_tag("aws.region") == region
        assert span.get_tag("region") == region
        assert span.get_tag("aws.operation") == "PublishBatch"
        assert span.get_tag("params.MessageBody") is None
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.sns"
        assert span.resource == "sns.publishbatch"

        # receive message using SQS and ensure headers are present
        assert len(response["Messages"]) == 1
        msg = response["Messages"][0]
        assert msg is not None
        msg_body = json.loads(msg["Body"])
        msg_str = msg_body["Message"]
        assert msg_str == "ironmaiden"
        msg_attr = msg_body["MessageAttributes"]
        assert msg_attr.get("_datadog") is not None
        headers = json.loads(base64.b64decode(msg_attr["_datadog"]["Value"]))
        assert headers is not None
        assert get_128_bit_trace_id_from_headers(headers) == span.trace_id
        assert headers[HTTP_HEADER_PARENT_ID] == str(span.span_id)

    @mock_sns
    @mock_sqs
    def test_sns_send_message_batch_trace_injection_with_max_message_attributes(self):
        region = "us-east-1"
        sns = self.session.create_client("sns", region_name=region, endpoint_url="http://localhost:4566")

        topic = sns.create_topic(Name="testTopic")

        topic_arn = topic["TopicArn"]
        sqs_url = self.sqs_test_queue["QueueUrl"]
        url_parts = sqs_url.split("/")
        sqs_arn = f"arn:aws:sqs:{region}:{url_parts[-2]}:{url_parts[-1]}"
        sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=sqs_arn)
        self.reset()  # Clear spans from setup operations

        message_attributes = {
            "one": {"DataType": "String", "StringValue": "one"},
            "two": {"DataType": "String", "StringValue": "two"},
            "three": {"DataType": "String", "StringValue": "three"},
            "four": {"DataType": "String", "StringValue": "four"},
            "five": {"DataType": "String", "StringValue": "five"},
            "six": {"DataType": "String", "StringValue": "six"},
            "seven": {"DataType": "String", "StringValue": "seven"},
            "eight": {"DataType": "String", "StringValue": "eight"},
            "nine": {"DataType": "String", "StringValue": "nine"},
            "ten": {"DataType": "String", "StringValue": "ten"},
        }
        entries = [
            {"Id": "1", "Message": "ironmaiden", "MessageAttributes": message_attributes},
            {"Id": "2", "Message": "megadeth", "MessageAttributes": message_attributes},
        ]
        sns.publish_batch(TopicArn=topic_arn, PublishBatchRequestEntries=entries)
        spans = self.get_spans()

        # get SNS messages via SQS
        response = self.sqs_client.receive_message(
            QueueUrl=self.sqs_test_queue["QueueUrl"],
            MessageAttributeNames=["_datadog"],
            WaitTimeSeconds=2,
        )

        # clean up resources
        sns.delete_topic(TopicArn=topic_arn)

        # check if the appropriate span was generated
        assert spans
        span = spans[0]
        assert len(spans) == 1
        assert spans[0].resource == "sns.publishbatch"
        assert span.get_tag("aws.region") == region
        assert span.get_tag("region") == region
        assert span.get_tag("aws.operation") == "PublishBatch"
        assert span.get_tag("params.MessageBody") is None
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.sns"
        assert span.resource == "sns.publishbatch"
        trace_json = span.get_tag("params.MessageAttributes._datadog.StringValue")
        assert trace_json is None

        # receive message using SQS and ensure headers are present
        assert response.get("Messages"), response
        assert len(response["Messages"]) == 1
        msg = response["Messages"][0]
        assert msg is not None
        msg_body = json.loads(msg["Body"])
        msg_str = msg_body["Message"]
        assert msg_str == "ironmaiden"
        msg_attr = msg_body["MessageAttributes"]
        assert msg_attr.get("_datadog") is None

    def _kinesis_get_shard_iterator(self, client, stream_name, shard_id):
        response = client.get_shard_iterator(StreamName=stream_name, ShardId=shard_id, ShardIteratorType="TRIM_HORIZON")
        shard_iterator = response["ShardIterator"]

        return shard_iterator

    def _kinesis_create_stream(self, client, stream_name):
        client.create_stream(StreamName=stream_name, ShardCount=1)
        stream = client.describe_stream(StreamName=stream_name)["StreamDescription"]
        shard_id = stream["Shards"][0]["ShardId"]

        return shard_id, stream["StreamARN"]

    def _kinesis_get_records(self, client, shard_iterator, stream_arn, enable_stream_arn=False):
        response = None
        if enable_stream_arn:
            response = client.get_records(ShardIterator=shard_iterator, StreamARN=stream_arn)
        else:
            response = client.get_records(ShardIterator=shard_iterator)
        records = response["Records"]

        return records

    def _kinesis_assert_spans(self):
        spans = self.get_spans()
        assert spans
        assert len(spans) == 1

        span = spans[0]
        assert span.get_tag("aws.region") == "us-east-1"
        assert span.get_tag("region") == "us-east-1"
        assert span.get_tag("params.MessageBody") is None

        assert span.get_tag("component") == "botocore"
        assert span.get_tag("span.kind"), "client"
        assert_is_measured(span)
        assert_span_http_status_code(span, 200)
        assert span.service == "aws.kinesis"

        return span

    def _kinesis_assert_record(self, record, span):
        record_data = record["Data"]
        assert record_data is not None

        decoded_record_data = {}
        try:
            decoded_record_data = record_data.decode("ascii")
            decoded_record_data_json = json.loads(decoded_record_data)
            headers = decoded_record_data_json["_datadog"]
            assert headers is not None
            assert get_128_bit_trace_id_from_headers(headers) == span.trace_id
            assert headers[HTTP_HEADER_PARENT_ID] == str(span.span_id)
        except Exception:
            # injection was not successful, so record should be exceeding 1MB in size
            decoded_record_data = json.loads(base64.b64decode(record_data).decode("ascii"))
            assert "_datadog" not in decoded_record_data

        return decoded_record_data

    @mock_kinesis
    def test_kinesis_get_records_empty_poll_disabled(self):
        # Tests that no span is created when empty poll is disabled and we received no records.
        with self.override_config("botocore", dict(empty_poll_enabled=False)):
            client = self.session.create_client("kinesis", region_name="us-east-1")

            stream_name = "kinesis_get_records_empty_poll_disabled"
            shard_id, _ = self._kinesis_create_stream(client, stream_name)

            shard_iterator = self._kinesis_get_shard_iterator(client, stream_name, shard_id)

            # pop any spans created from previous operations
            spans = self.pop_spans()

            response = None
            response = client.get_records(ShardIterator=shard_iterator)
            records = response["Records"]

            assert len(records) == 0

            spans = self.get_spans()
            assert len(spans) == 0

    @mock_kinesis
    def test_kinesis_get_records_empty_poll_enabled(self):
        # Tests that a span is created when empty poll is enabled and we received no records.
        with self.override_config("botocore", dict(empty_poll_enabled=True)):
            client = self.session.create_client("kinesis", region_name="us-east-1")

            stream_name = "kinesis_get_records_empty_poll_enabled"
            shard_id, _ = self._kinesis_create_stream(client, stream_name)

            shard_iterator = self._kinesis_get_shard_iterator(client, stream_name, shard_id)

            # pop any spans created from previous operations
            spans = self.pop_spans()

            response = None
            response = client.get_records(ShardIterator=shard_iterator)
            records = response["Records"]

            assert len(records) == 0

            spans = self.get_spans()
            assert len(spans) == 1

    @mock_sqs
    def test_sqs_get_records_empty_poll_disabled(self):
        # Tests that no span is created when empty poll is disabled and we received no records.
        with self.override_config("botocore", dict(empty_poll_enabled=False)):
            # pop any spans created from previous operations
            spans = self.pop_spans()

            response = None
            response = self.sqs_client.receive_message(
                QueueUrl=self.sqs_test_queue["QueueUrl"],
                MessageAttributeNames=["_datadog"],
                WaitTimeSeconds=2,
            )

            assert "Messages" not in response

            spans = self.get_spans()
            assert len(spans) == 0

    @mock_sqs
    def test_sqs_get_records_empty_poll_enabled(self):
        # Tests that a span is created when empty poll is enabled and we received no records.
        with self.override_config("botocore", dict(empty_poll_enabled=True)):
            # pop any spans created from previous operations
            spans = self.pop_spans()

            response = None
            response = self.sqs_client.receive_message(
                QueueUrl=self.sqs_test_queue["QueueUrl"],
                MessageAttributeNames=["_datadog"],
                WaitTimeSeconds=2,
            )

            assert "Messages" not in response

            spans = self.get_spans()
            assert len(spans) == 1

    def _test_kinesis_put_record_trace_injection(self, test_name, data, client=None, enable_stream_arn=False):
        if not client:
            client = self.session.create_client("kinesis", region_name="us-east-1")

        stream_name = "kinesis_put_record_" + test_name
        shard_id, stream_arn = self._kinesis_create_stream(client, stream_name)
        self.reset()  # Clear spans from setup operations (create_stream, describe_stream)

        partition_key = "1234"

        if enable_stream_arn:
            client.put_record(StreamName=stream_name, Data=data, PartitionKey=partition_key, StreamARN=stream_arn)
        else:
            client.put_record(StreamName=stream_name, Data=data, PartitionKey=partition_key)

        # assert commons for span
        span = self._kinesis_assert_spans()

        # assert operation specifics for span
        assert span.get_tag("aws.operation") == "PutRecord"
        assert span.resource == "kinesis.putrecord"

        shard_iterator = self._kinesis_get_shard_iterator(client, stream_name, shard_id)
        records = self._kinesis_get_records(client, shard_iterator, stream_arn, enable_stream_arn=enable_stream_arn)

        # assert commons for records
        decoded_record_data = self._kinesis_assert_record(records[0], span)

        # assert operation specifics for records
        assert len(records) == 1

        client.delete_stream(StreamName=stream_name)

        return decoded_record_data

    def _test_kinesis_put_records_trace_injection(
        self, test_name, data, client=None, enable_stream_arn=False, verify=True
    ):
        if not client:
            client = self.session.create_client("kinesis", region_name="us-east-1")

        stream_name = "kinesis_put_records_" + test_name
        shard_id, stream_arn = self._kinesis_create_stream(client, stream_name)
        self.reset()  # Clear spans from setup operations (create_stream, describe_stream)

        if enable_stream_arn:
            client.put_records(StreamName=stream_name, Records=data, StreamARN=stream_arn)
        else:
            client.put_records(StreamName=stream_name, Records=data)
        if not verify:
            return None
        # assert commons for span
        span = self._kinesis_assert_spans()

        # assert operation specifics for span
        assert span.get_tag("aws.operation") == "PutRecords"
        assert span.resource == "kinesis.putrecords"

        shard_iterator = self._kinesis_get_shard_iterator(client, stream_name, shard_id)
        records = self._kinesis_get_records(client, shard_iterator, stream_arn, enable_stream_arn=enable_stream_arn)

        # assert commons for records
        decoded_record_data = self._kinesis_assert_record(records[0], span)

        # assert operation specifics for records
        assert len(records) == len(data)

        for record in records[1:]:
            self._kinesis_assert_record(record, span)

        client.delete_stream(StreamName=stream_name)

        return decoded_record_data

    def _kinesis_generate_records(self, data, n):
        return [{"Data": data, "PartitionKey": "1234"} for _ in range(n)]

    @mock_kinesis
    def test_kinesis_put_record_json_string_trace_injection(self):
        # dict -> json string
        data = json.dumps({"json": "string"})

        self._test_kinesis_put_record_trace_injection("json_string", data)

    @mock_kinesis
    def test_kinesis_put_record_bytes_trace_injection(self):
        # dict -> json string -> bytes
        json_string = json.dumps({"json-string": "bytes"})
        data = json_string.encode()

        self._test_kinesis_put_record_trace_injection("json_string_bytes", data)

    @mock_kinesis
    def test_kinesis_put_record_base64_trace_injection(self):
        # dict -> json string -> bytes -> base64
        json_string = json.dumps({"json-string": "bytes-base64"})
        string_bytes = json_string.encode()
        data = base64.b64encode(string_bytes)

        self._test_kinesis_put_record_trace_injection("json_string_bytes_base64", data)

    @mock_kinesis
    def test_kinesis_put_record_base64_max_size(self):
        # dict -> json string -> bytes -> base64
        json_string = json.dumps({"json-string": "x" * (1 << 20)})
        string_bytes = json_string.encode()
        data = base64.b64encode(string_bytes)

        self._test_kinesis_put_record_trace_injection("json_string_bytes_base64_max_size", data)

    @mock_kinesis
    def test_kinesis_put_records_json_trace_injection(self):
        # (dict -> json string)[]
        data = json.dumps({"json": "string"})
        records = self._kinesis_generate_records(data, 2)

        self._test_kinesis_put_records_trace_injection("json_string", records)

    @mock_kinesis
    def test_kinesis_put_records_bytes_trace_injection(self):
        # dict -> json string -> bytes
        json_string = json.dumps({"json-string": "bytes"})
        data = json_string.encode()
        records = self._kinesis_generate_records(data, 2)

        self._test_kinesis_put_records_trace_injection("json_string_bytes", records)

    def test_kinesis_put_records_trace_injection_skips_oversized_record(self):
        from ddtrace.contrib.internal.botocore.services import kinesis as kinesis_service

        injected_headers = {"x-datadog-trace-id": "1" * 32, "x-datadog-parent-id": "2" * 16}
        empty_record_json = json.dumps({"json-string": ""})
        empty_record_with_headers_json = json.dumps({"json-string": "", "_datadog": injected_headers})
        header_size = len(empty_record_with_headers_json) - len(empty_record_json)
        oversized_record_value = "x" * (
            kinesis_service.MAX_KINESIS_DATA_SIZE - len(empty_record_json) - header_size + 1
        )

        records = [
            {"Data": json.dumps({"json-string": "small"}), "PartitionKey": "1234"},
            {"Data": json.dumps({"json-string": oversized_record_value}), "PartitionKey": "1234"},
        ]
        original_oversized_record = records[1]["Data"]

        def inject_headers(_, payload):
            payload[2]["_datadog"] = dict(injected_headers)

        with mock.patch.object(kinesis_service.core, "dispatch", side_effect=inject_headers):
            for record, should_inject_trace_context in kinesis_service.select_records_for_injection(
                {"Records": records}, True
            ):
                kinesis_service.update_record(
                    mock.Mock(), record, "stream", inject_trace_context=should_inject_trace_context
                )

        assert json.loads(records[0]["Data"])["_datadog"] == injected_headers
        assert records[1]["Data"] == original_oversized_record

    def _kinesis_update_record_with_headers(self, record):
        from ddtrace.contrib.internal.botocore.services import kinesis as kinesis_service

        injected_headers = {"x-datadog-trace-id": "1" * 32, "x-datadog-parent-id": "2" * 16}

        def inject_headers(_, payload):
            payload[2]["_datadog"] = dict(injected_headers)

        with mock.patch.object(kinesis_service.core, "dispatch", side_effect=inject_headers):
            kinesis_service.update_record(mock.Mock(), record, "stream", inject_trace_context=True)

        return injected_headers

    def _kinesis_record_with_injected_size(self, injected_size, partition_key):
        # Build a record whose serialized data, after header injection, is exactly ``injected_size`` characters.
        headers = {"x-datadog-trace-id": "1" * 32, "x-datadog-parent-id": "2" * 16}
        base = len(json.dumps({"json-string": "", "_datadog": headers}))
        value = "x" * (injected_size - base)
        return {"Data": json.dumps({"json-string": value}), "PartitionKey": partition_key}

    def test_kinesis_trace_injection_counts_partition_key_bytes(self):
        from ddtrace.contrib.internal.botocore.services import kinesis as kinesis_service

        # The data alone is under the limit in characters; with the multibyte partition key's
        # UTF-8 bytes added it exceeds 1 MiB, so injection must be skipped (matches dd-trace-js).
        partition_key = "\u00e9" * 200
        record = self._kinesis_record_with_injected_size(kinesis_service.MAX_KINESIS_DATA_SIZE - 100, partition_key)
        original = record["Data"]

        self._kinesis_update_record_with_headers(record)

        assert record["Data"] == original

    def test_kinesis_trace_injection_allows_exactly_max_size(self):
        from ddtrace.contrib.internal.botocore.services import kinesis as kinesis_service

        # Total bytes (data + partition key) equal to the limit are still injected, like dd-trace-js (``>``).
        record = self._kinesis_record_with_injected_size(kinesis_service.MAX_KINESIS_DATA_SIZE - 4, "1234")

        headers = self._kinesis_update_record_with_headers(record)

        assert json.loads(record["Data"])["_datadog"] == headers

    @mock_kinesis
    def test_kinesis_put_records_base64_trace_injection(self):
        # dict -> json string -> bytes
        json_string = json.dumps({"json-string": "bytes-base64"})
        string_bytes = json_string.encode()
        data = base64.b64encode(string_bytes)
        records = self._kinesis_generate_records(data, 2)

        self._test_kinesis_put_records_trace_injection("json_string_bytes_base64", records)

    @mock_kinesis
    def test_kinesis_put_records_newline_json_trace_injection(self):
        # (dict -> json string + new line)[]
        data = json.dumps({"json": "string"}) + "\n"
        records = self._kinesis_generate_records(data, 2)

        decoded_record_data = self._test_kinesis_put_records_trace_injection("json_string", records)

        assert decoded_record_data.endswith("\n")

    @mock_kinesis
    def test_kinesis_put_records_unparsable_data_object_avoid_nonetype_error(self):
        # If the data is unparsable we should not error in tracer code
        records = [{"Data": b"", "PartitionKey": "1234"}]
        self._test_kinesis_put_records_trace_injection("unparsable_data_obj", records, verify=False)

    @mock_kinesis
    def test_kinesis_put_records_newline_bytes_trace_injection(self):
        # (dict -> json string -> bytes + new line)[]
        json_string = json.dumps({"json-string": "bytes"}) + "\n"
        data = json_string.encode()
        records = self._kinesis_generate_records(data, 2)

        decoded_record_data = self._test_kinesis_put_records_trace_injection("json_string", records)

        assert decoded_record_data.endswith("\n")

    @mock_kinesis
    def test_kinesis_parenting(self):
        client = self.session.create_client("kinesis", region_name="us-east-1")
        stream_name = "test"

        partition_key = "1234"
        data = [
            {"Data": json.dumps({"Hello": "World"}), "PartitionKey": partition_key},
            {"Data": json.dumps({"foo": "bar"}), "PartitionKey": partition_key},
        ]

        with self.tracer.trace("kinesis.manual_span"):
            client.create_stream(StreamName=stream_name, ShardCount=1)
            client.put_records(StreamName=stream_name, Records=data)

        spans = self.get_spans()

        assert spans[0].name == "kinesis.manual_span"

        assert spans[1].service == "aws.kinesis"
        assert spans[1].name == "kinesis.command"
        assert spans[1].parent_id == spans[0].span_id

        assert spans[2].service == "aws.kinesis"
        assert spans[2].name == "kinesis.command"
        assert spans[2].parent_id == spans[0].span_id

    @mock_sqs
    def test_sqs_parenting(self):
        with self.tracer.trace("sqs.manual_span"):
            self.sqs_client.send_message(QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world")

        spans = self.get_spans()

        assert spans[0].name == "sqs.manual_span"

        assert spans[1].service == "aws.sqs"
        assert spans[1].name == "sqs.command"
        assert spans[1].parent_id == spans[0].span_id

    @mock_kinesis
    def test_kinesis_put_records_newline_base64_trace_injection(self):
        # (dict -> json string -> bytes -> base64 + new line)[]
        json_string = json.dumps({"json-string": "bytes-base64"}) + "\n"
        string_bytes = json_string.encode("ascii")
        data = base64.b64encode(string_bytes)
        records = self._kinesis_generate_records(data, 2)

        decoded_record_data = self._test_kinesis_put_records_trace_injection("json_string", records)
        assert decoded_record_data.endswith("\n")

    @mock_kinesis
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_schematized_kinesis_client_default(self):
        client = self.session.create_client("kinesis", region_name="us-east-1")
        stream_name = "test"

        partition_key = "1234"
        data = [
            {"Data": json.dumps({"Hello": "World"}), "PartitionKey": partition_key},
            {"Data": json.dumps({"foo": "bar"}), "PartitionKey": partition_key},
        ]

        client.create_stream(StreamName=stream_name, ShardCount=1)
        client.put_records(StreamName=stream_name, Records=data)

        spans = self.get_spans()
        assert spans[0].service == "aws.kinesis"
        assert spans[0].name == "kinesis.command"
        assert spans[1].service == "aws.kinesis"
        assert spans[1].name == "kinesis.command"

    @mock_kinesis
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_kinesis_client_v0(self):
        client = self.session.create_client("kinesis", region_name="us-east-1")
        stream_name = "test"

        partition_key = "1234"
        data = [
            {"Data": json.dumps({"Hello": "World"}), "PartitionKey": partition_key},
            {"Data": json.dumps({"foo": "bar"}), "PartitionKey": partition_key},
        ]
        client.create_stream(StreamName=stream_name, ShardCount=1)
        client.put_records(StreamName=stream_name, Records=data)

        spans = self.get_spans()
        assert spans[0].service == "aws.kinesis"
        assert spans[0].name == "kinesis.command"
        assert spans[1].service == "aws.kinesis"
        assert spans[1].name == "kinesis.command"

    @mock_kinesis
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_kinesis_client_v1(self):
        client = self.session.create_client("kinesis", region_name="us-east-1")
        stream_name = "test"

        partition_key = "1234"
        data = [
            {"Data": json.dumps({"Hello": "World"}), "PartitionKey": partition_key},
            {"Data": json.dumps({"foo": "bar"}), "PartitionKey": partition_key},
        ]
        client.create_stream(StreamName=stream_name, ShardCount=1)
        client.put_records(StreamName=stream_name, Records=data)

        spans = self.get_spans()
        assert spans[0].service == "mysvc"
        assert spans[0].name == "aws.kinesis.request"
        assert spans[1].service == "mysvc"
        assert spans[1].name == "aws.kinesis.send"

    @mock_kinesis
    @TracerTestCase.run_in_subprocess(env_overrides=dict())
    def test_schematized_unspecified_service_kinesis_client_default(self):
        client = self.session.create_client("kinesis", region_name="us-east-1")
        stream_name = "test"

        partition_key = "1234"
        data = [
            {"Data": json.dumps({"Hello": "World"}), "PartitionKey": partition_key},
            {"Data": json.dumps({"foo": "bar"}), "PartitionKey": partition_key},
        ]
        client.create_stream(StreamName=stream_name, ShardCount=1)
        client.put_records(StreamName=stream_name, Records=data)

        spans = self.get_spans()
        assert spans[0].service == "aws.kinesis"
        assert spans[0].name == "kinesis.command"
        assert spans[1].service == "aws.kinesis"
        assert spans[1].name == "kinesis.command"

    @mock_kinesis
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_unspecified_service_kinesis_client_v0(self):
        client = self.session.create_client("kinesis", region_name="us-east-1")
        stream_name = "test"

        partition_key = "1234"
        data = [
            {"Data": json.dumps({"Hello": "World"}), "PartitionKey": partition_key},
            {"Data": json.dumps({"foo": "bar"}), "PartitionKey": partition_key},
        ]
        client.create_stream(StreamName=stream_name, ShardCount=1)
        client.put_records(StreamName=stream_name, Records=data)

        spans = self.get_spans()
        assert spans[0].service == "aws.kinesis"
        assert spans[0].name == "kinesis.command"
        assert spans[1].service == "aws.kinesis"
        assert spans[1].name == "kinesis.command"

    @mock_kinesis
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_unspecified_service_kinesis_client_v1(self):
        client = self.session.create_client("kinesis", region_name="us-east-1")
        stream_name = "test"

        partition_key = "1234"
        data = [
            {"Data": json.dumps({"Hello": "World"}), "PartitionKey": partition_key},
            {"Data": json.dumps({"foo": "bar"}), "PartitionKey": partition_key},
        ]
        client.create_stream(StreamName=stream_name, ShardCount=1)
        client.put_records(StreamName=stream_name, Records=data)

        spans = self.get_spans()
        assert spans[0].service == DEFAULT_SPAN_SERVICE_NAME
        assert spans[0].name == "aws.kinesis.request"
        assert spans[1].service == DEFAULT_SPAN_SERVICE_NAME
        assert spans[1].name == "aws.kinesis.send"

    def test_secretsmanager(self):
        from moto import mock_secretsmanager

        with mock_secretsmanager():
            client = self.session.create_client("secretsmanager", region_name="us-east-1")

            resp = client.create_secret(Name="/my/secrets", SecretString="supersecret-string")
            assert resp["ResponseMetadata"]["HTTPStatusCode"] == 200

            spans = self.get_spans()
            assert len(spans) == 1
            span = spans[0]

            assert span.name == "secretsmanager.command"
            assert span.resource == "secretsmanager.createsecret"
            assert span.get_tag("params.Name") is None
            assert span.get_tag("aws.operation") == "CreateSecret"
            assert span.get_tag("aws.region") == "us-east-1"
            assert span.get_tag("region") == "us-east-1"
            assert span.get_tag("aws.agent") == "botocore"
            assert span.get_tag("http.status_code") == "200"
            assert span.get_tag("params.SecretString") is None
            assert span.get_tag("params.SecretBinary") is None

    def test_secretsmanager_binary(self):
        from moto import mock_secretsmanager

        with mock_secretsmanager():
            client = self.session.create_client("secretsmanager", region_name="us-east-1")

            resp = client.create_secret(Name="/my/secrets", SecretBinary=b"supersecret-binary")
            assert resp["ResponseMetadata"]["HTTPStatusCode"] == 200

            spans = self.get_spans()
            assert len(spans) == 1
            span = spans[0]

            assert span.name == "secretsmanager.command"
            assert span.resource == "secretsmanager.createsecret"
            assert span.get_tag("params.Name") is None
            assert span.get_tag("aws.operation") == "CreateSecret"
            assert span.get_tag("aws.region") == "us-east-1"
            assert span.get_tag("region") == "us-east-1"
            assert span.get_tag("aws.agent") == "botocore"
            assert span.get_tag("http.status_code") == "200"
            assert span.get_tag("params.SecretString") is None
            assert span.get_tag("params.SecretBinary") is None

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_schematized_secretsmanager_default(self):
        from moto import mock_secretsmanager

        with mock_secretsmanager():
            client = self.session.create_client("secretsmanager", region_name="us-east-1")

            resp = client.create_secret(Name="/my/secrets", SecretString="supersecret-string")
            assert resp["ResponseMetadata"]["HTTPStatusCode"] == 200

            spans = self.get_spans()
            assert len(spans) == 1
            span = spans[0]

            assert span.service == "aws.secretsmanager"
            assert span.name == "secretsmanager.command"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_secretsmanager_v0(self):
        from moto import mock_secretsmanager

        with mock_secretsmanager():
            client = self.session.create_client("secretsmanager", region_name="us-east-1")

            resp = client.create_secret(Name="/my/secrets", SecretString="supersecret-string")
            assert resp["ResponseMetadata"]["HTTPStatusCode"] == 200

            spans = self.get_spans()
            assert len(spans) == 1
            span = spans[0]

            assert span.service == "aws.secretsmanager"
            assert span.name == "secretsmanager.command"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_secretsmanager_v1(self):
        from moto import mock_secretsmanager

        with mock_secretsmanager():
            client = self.session.create_client("secretsmanager", region_name="us-east-1")

            resp = client.create_secret(Name="/my/secrets", SecretString="supersecret-string")
            assert resp["ResponseMetadata"]["HTTPStatusCode"] == 200

            spans = self.get_spans()
            assert len(spans) == 1
            span = spans[0]

            assert span.service == "mysvc"
            assert span.name == "aws.secretsmanager.request"

    @TracerTestCase.run_in_subprocess(env_overrides=dict())
    def test_schematized_unspecified_service_secretsmanager_default(self):
        from moto import mock_secretsmanager

        with mock_secretsmanager():
            client = self.session.create_client("secretsmanager", region_name="us-east-1")

            resp = client.create_secret(Name="/my/secrets", SecretString="supersecret-string")
            assert resp["ResponseMetadata"]["HTTPStatusCode"] == 200

            spans = self.get_spans()
            assert len(spans) == 1
            span = spans[0]

            assert span.service == "aws.secretsmanager"
            assert span.name == "secretsmanager.command"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_unspecified_service_secretsmanager_v0(self):
        from moto import mock_secretsmanager

        with mock_secretsmanager():
            client = self.session.create_client("secretsmanager", region_name="us-east-1")

            resp = client.create_secret(Name="/my/secrets", SecretString="supersecret-string")
            assert resp["ResponseMetadata"]["HTTPStatusCode"] == 200

            spans = self.get_spans()
            assert len(spans) == 1
            span = spans[0]

            assert span.service == "aws.secretsmanager"
            assert span.name == "secretsmanager.command"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_unspecified_service_secretsmanager_v1(self):
        from moto import mock_secretsmanager

        with mock_secretsmanager():
            client = self.session.create_client("secretsmanager", region_name="us-east-1")

            resp = client.create_secret(Name="/my/secrets", SecretString="supersecret-string")
            assert resp["ResponseMetadata"]["HTTPStatusCode"] == 200

            spans = self.get_spans()
            assert len(spans) == 1
            span = spans[0]

            assert span.service == DEFAULT_SPAN_SERVICE_NAME
            assert span.name == "aws.secretsmanager.request"

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_URLLIB3_ENABLED="false", DD_SERVICE="tests.contrib.botocore")
    )
    @snapshot(ignores=snapshot_ignores)
    @mock_sqs
    def test_aws_payload_tagging_sqs(self):
        with self.override_config("botocore", dict(payload_tagging_request="all", payload_tagging_response="all")):
            message_attributes = {
                "one": {"DataType": "String", "StringValue": "one"},
                "two": {"DataType": "String", "StringValue": "two"},
                "three": {"DataType": "String", "StringValue": "three"},
                "four": {"DataType": "String", "StringValue": "four"},
                "five": {"DataType": "String", "StringValue": "five"},
                "six": {"DataType": "String", "StringValue": "six"},
                "seven": {"DataType": "String", "StringValue": "seven"},
                "eight": {"DataType": "String", "StringValue": "eight"},
                "nine": {"DataType": "String", "StringValue": "nine"},
                "ten": {"DataType": "String", "StringValue": "ten"},
            }
            with self.assertLogs("ddtrace.contrib.internal.botocore.services.sqs", level="WARNING"):
                self.sqs_client.send_message(
                    QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world", MessageAttributes=message_attributes
                )
            spans = self.get_spans()
            assert spans
            assert len(spans) == 1
            span = spans[0]
            assert span.get_tag("aws.region") == "us-east-1"
            assert span.get_tag("region") == "us-east-1"
            assert span.get_tag("aws.operation") == "SendMessage"
            assert span.get_tag("params.MessageBody") is None
            assert span.get_tag("component") == "botocore"
            assert span.get_tag("span.kind"), "client"
            assert_is_measured(span)
            assert_span_http_status_code(span, 200)
            assert span.service == "aws.sqs"
            assert span.resource == "sqs.sendmessage"
            trace_json = span.get_tag("params.MessageAttributes._datadog.StringValue")
            assert trace_json is None
            response = self.sqs_client.receive_message(
                QueueUrl=self.sqs_test_queue["QueueUrl"],
                MessageAttributeNames=["_datadog"],
                WaitTimeSeconds=2,
            )
            assert len(response["Messages"]) == 1
            trace_in_message = "MessageAttributes" in response["Messages"][0]
            assert trace_in_message is False

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_URLLIB3_ENABLED="false", DD_SERVICE="tests.contrib.botocore")
    )
    @snapshot(ignores=snapshot_ignores)
    @mock_sqs
    def test_aws_payload_tagging_sqs_invalid_config(self):
        # Recreate setUp operations to ensure spans are captured by snapshot test
        # (setUp spans are sent before snapshot context starts)
        for queue_url in self.sqs_client.list_queues().get("QueueUrls", []):
            self.sqs_client.delete_queue(QueueUrl=queue_url)
        self.sqs_test_queue = self.sqs_client.create_queue(QueueName=self.queue_name)

        with self.override_config(
            "botocore",
            dict(payload_tagging_request="non_json_path", payload_tagging_response="$..Attr ibutes.PlatformCredential"),
        ):
            message_attributes = {
                "one": {"DataType": "String", "StringValue": "one"},
                "two": {"DataType": "String", "StringValue": "two"},
                "three": {"DataType": "String", "StringValue": "three"},
                "four": {"DataType": "String", "StringValue": "four"},
                "five": {"DataType": "String", "StringValue": "five"},
                "six": {"DataType": "String", "StringValue": "six"},
                "seven": {"DataType": "String", "StringValue": "seven"},
                "eight": {"DataType": "String", "StringValue": "eight"},
                "nine": {"DataType": "String", "StringValue": "nine"},
                "ten": {"DataType": "String", "StringValue": "ten"},
            }
            with self.assertLogs("ddtrace.contrib.internal.botocore.services.sqs", level="WARNING"):
                self.sqs_client.send_message(
                    QueueUrl=self.sqs_test_queue["QueueUrl"], MessageBody="world", MessageAttributes=message_attributes
                )

            self.sqs_client.receive_message(
                QueueUrl=self.sqs_test_queue["QueueUrl"],
                MessageAttributeNames=["_datadog"],
                WaitTimeSeconds=2,
            )

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_URLLIB3_ENABLED="false", DD_SERVICE="tests.contrib.botocore")
    )
    @snapshot(ignores=snapshot_ignores)
    @mock_sns
    @mock_sqs
    def test_aws_payload_tagging_sns(self):
        with self.override_config("botocore", dict(payload_tagging_request="all", payload_tagging_response="all")):
            region = "us-east-1"
            sns = self.session.create_client("sns", region_name=region, endpoint_url="http://localhost:4566")

            topic = sns.create_topic(Name="testTopic")

            topic_arn = topic["TopicArn"]
            sqs_url = self.sqs_test_queue["QueueUrl"]
            url_parts = sqs_url.split("/")
            sqs_arn = f"arn:aws:sqs:{region}:{url_parts[-2]}:{url_parts[-1]}"
            sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=sqs_arn)

            message_attributes = {
                "one": {"DataType": "String", "StringValue": "one"},
                "two": {"DataType": "String", "StringValue": "two"},
                "three": {"DataType": "String", "StringValue": "three"},
                "four": {"DataType": "String", "StringValue": "four"},
                "five": {"DataType": "String", "StringValue": "five"},
                "six": {"DataType": "String", "StringValue": "six"},
                "seven": {"DataType": "String", "StringValue": "seven"},
                "eight": {"DataType": "String", "StringValue": "eight"},
                "nine": {"DataType": "String", "StringValue": "nine"},
                "ten": {"DataType": "String", "StringValue": "ten"},
            }
            entries = [
                {"Id": "1", "Message": "ironmaiden", "MessageAttributes": message_attributes},
                {"Id": "2", "Message": "megadeth", "MessageAttributes": message_attributes},
            ]
            with self.assertLogs("ddtrace.contrib.internal.botocore.services.sqs", level="WARNING"):
                sns.publish_batch(TopicArn=topic_arn, PublishBatchRequestEntries=entries)
            self.get_spans()

            # get SNS messages via SQS
            self.sqs_client.receive_message(
                QueueUrl=self.sqs_test_queue["QueueUrl"],
                MessageAttributeNames=["_datadog"],
                WaitTimeSeconds=2,
            )

            # clean up resources
            sns.delete_topic(TopicArn=topic_arn)

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_URLLIB3_ENABLED="false", DD_SERVICE="tests.contrib.botocore")
    )
    @snapshot(ignores=snapshot_ignores)
    @mock_sns
    @mock_sqs
    def test_aws_payload_tagging_sns_valid_config(self):
        with self.override_config(
            "botocore",
            dict(
                payload_tagging_request=(
                    "$..PublishBatchRequestEntries.[*].Message,$..PublishBatchRequestEntries.[*].Id"
                ),
                payload_tagging_response="$..HTTPHeaders.*",
            ),
        ):
            region = "us-east-1"
            sns = self.session.create_client("sns", region_name=region, endpoint_url="http://localhost:4566")

            topic = sns.create_topic(Name="testTopic")

            topic_arn = topic["TopicArn"]
            sqs_url = self.sqs_test_queue["QueueUrl"]
            url_parts = sqs_url.split("/")
            sqs_arn = f"arn:aws:sqs:{region}:{url_parts[-2]}:{url_parts[-1]}"
            sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=sqs_arn)

            message_attributes = {
                "one": {"DataType": "String", "StringValue": "one"},
                "two": {"DataType": "String", "StringValue": "two"},
                "three": {"DataType": "String", "StringValue": "three"},
                "f.our": {"DataType": "String", "StringValue": "four"},
                "five": {"DataType": "String", "StringValue": "five"},
                "six": {"DataType": "String", "StringValue": "six"},
                "seven": {"DataType": "String", "StringValue": "seven"},
                "eight": {"DataType": "String", "StringValue": "eight"},
                "nine": {"DataType": "String", "StringValue": "nine"},
                "ten": {"DataType": "String", "StringValue": "ten"},
            }
            entries = [
                {"Id": "1", "Message": "ironmaiden", "MessageAttributes": message_attributes},
                {"Id": "2", "Message": "megadeth", "MessageAttributes": message_attributes},
            ]
            with self.assertLogs("ddtrace.contrib.internal.botocore.services.sqs", level="WARNING"):
                sns.publish_batch(TopicArn=topic_arn, PublishBatchRequestEntries=entries)
            self.get_spans()

            # get SNS messages via SQS
            self.sqs_client.receive_message(
                QueueUrl=self.sqs_test_queue["QueueUrl"],
                MessageAttributeNames=["_datadog"],
                WaitTimeSeconds=2,
            )

            # clean up resources
            sns.delete_topic(TopicArn=topic_arn)

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_URLLIB3_ENABLED="false", DD_SERVICE="tests.contrib.botocore")
    )
    @snapshot(ignores=snapshot_ignores)
    @mock_s3
    def test_aws_payload_tagging_s3(self):
        with self.override_config("botocore", dict(payload_tagging_request="all", payload_tagging_response="all")):
            s3 = self.session.create_client("s3", region_name="us-west-2")

            s3.list_buckets()
            s3.list_buckets()

            spans = self.get_spans()
            assert spans
            span = spans[0]
            assert len(spans) == 2
            assert_is_measured(span)
            assert span.get_tag("aws.operation") == "ListBuckets"
            assert span.get_tag("component") == "botocore"
            assert span.get_tag("span.kind"), "client"
            assert_span_http_status_code(span, 200)
            assert span.service == "aws.s3"
            assert span.resource == "s3.listbuckets"

            assert not span._get_links(), "no links, i.e. no span pointers"

            # testing for span error
            self.reset()
            with pytest.raises(Exception):
                s3.list_objects(bucket="mybucket")

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_URLLIB3_ENABLED="false", DD_SERVICE="tests.contrib.botocore")
    )
    @snapshot(ignores=snapshot_ignores)
    @mock_s3
    @pytest.mark.skip(reason="Flaky test")
    def test_aws_payload_tagging_s3_invalid_config(self):
        with self.override_config(
            "botocore",
            dict(payload_tagging_request="non_json_path", payload_tagging_response="$..Attr ibutes.PlatformCredential"),
        ):
            s3 = self.session.create_client("s3", region_name="us-west-2")

            s3.list_buckets()
            s3.list_buckets()

            # testing for span error
            self.reset()
            with pytest.raises(Exception):
                s3.list_objects(bucket="mybucket")

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_URLLIB3_ENABLED="false", DD_SERVICE="tests.contrib.botocore")
    )
    @snapshot(ignores=snapshot_ignores)
    @mock_dynamodb
    def test_dynamodb_payload_tagging(self):
        with self.override_config(
            "botocore",
            dict(payload_tagging_request="all", payload_tagging_response="all", payload_tagging_services="s3,dynamodb"),
        ):
            ddb = self.session.create_client("dynamodb", region_name="us-west-2")

            with self.override_config("botocore", dict(instrument_internals=True)):
                ddb.create_table(
                    TableName="foobar",
                    AttributeDefinitions=[{"AttributeName": "myattr", "AttributeType": "S"}],
                    KeySchema=[{"AttributeName": "myattr", "KeyType": "HASH"}],
                    BillingMode="PAY_PER_REQUEST",
                )
                ddb.put_item(TableName="foobar", Item={"myattr": {"S": "baz"}})
                ddb.get_item(TableName="foobar", Key={"myattr": {"S": "baz"}})

            spans = self.get_spans()
            assert spans
            span = spans[0]
            assert len(spans) == 6
            assert_is_measured(span)
            assert span.get_tag("aws.operation") == "CreateTable"
            assert span.get_tag("component") == "botocore"
            assert span.get_tag("span.kind"), "client"
            assert_span_http_status_code(span, 200)
            assert span.service == "aws.dynamodb"
            assert span.resource == "dynamodb.createtable"

            span = spans[1]
            assert span.name == "botocore.parsers.parse"
            assert span.get_tag("component") == "botocore"
            assert span.get_tag("span.kind"), "client"
            assert span.service == "aws.dynamodb"
            assert span.resource == "botocore.parsers.parse"

            span = spans[2]
            assert span.get_tag("aws.operation") == "PutItem"
            # Since the dynamodb_primary_key_names_for_tables isn't configured, we
            # cannot create span pointers for this item.
            assert not span._get_links()

    @pytest.mark.skip(reason="broken during period of skipping on main branch")
    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_URLLIB3_ENABLED="false", DD_SERVICE="tests.contrib.botocore")
    )
    @snapshot(ignores=snapshot_ignores)
    @mock_s3
    def test_aws_payload_tagging_s3_valid_config(self):
        with self.override_config(
            "botocore", dict(payload_tagging_request="$..bucket", payload_tagging_response="$..HTTPHeaders")
        ):
            s3 = self.session.create_client("s3", region_name="us-west-2")

            s3.list_buckets()
            s3.list_buckets()

            # testing for span error
            self.reset()
            with pytest.raises(Exception):
                s3.list_objects(bucket="mybucket")

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_URLLIB3_ENABLED="false", DD_SERVICE="tests.contrib.botocore")
    )
    @snapshot(ignores=snapshot_ignores)
    @mock_events
    @mock_sqs
    def test_aws_payload_tagging_eventbridge(self):
        with self.override_config("botocore", dict(payload_tagging_request="all", payload_tagging_response="all")):
            bridge = self.session.create_client("events", region_name="us-east-1", endpoint_url="http://localhost:4566")
            bridge.create_event_bus(Name="a-test-bus")

            entries = [
                {
                    "Source": "another-event-source",
                    "DetailType": "a-different-event-detail-type",
                    "Detail": json.dumps({"abc": "xyz"}),
                    "EventBusName": "a-test-bus",
                },
                {
                    "Source": "some-event-source",
                    "DetailType": "some-event-detail-type",
                    "Detail": json.dumps({"foo": "bar"}),
                    "EventBusName": "a-test-bus",
                },
            ]
            bridge.put_rule(
                Name="a-test-bus-rule",
                EventBusName="a-test-bus",
                EventPattern="""{"source": [{"prefix": ""}]}""",
                State="ENABLED",
            )

            bridge.list_rules()
            queue_url = self.sqs_test_queue["QueueUrl"]
            bridge.put_targets(
                Rule="a-test-bus-rule",
                Targets=[{"Id": "a-test-bus-rule-target", "Arn": "arn:aws:sqs:us-east-1:000000000000:Test"}],
            )

            bridge.put_events(Entries=entries)

            self.sqs_client.receive_message(QueueUrl=queue_url, WaitTimeSeconds=2)

            bridge.delete_event_bus(Name="a-test-bus")

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_URLLIB3_ENABLED="false", DD_SERVICE="tests.contrib.botocore")
    )
    @snapshot(ignores=snapshot_ignores)
    @mock_kinesis
    def test_aws_payload_tagging_kinesis(self):
        with self.override_config("botocore", dict(payload_tagging_request="all", payload_tagging_response="all")):
            client = self.session.create_client("kinesis", region_name="us-east-1")
            stream_name = "test"

            partition_key = "1234"
            data = [
                {"Data": json.dumps({"Hello": "World"}), "PartitionKey": partition_key},
                {"Data": json.dumps({"foo": "bar"}), "PartitionKey": partition_key},
            ]

            with self.tracer.trace("kinesis.manual_span"):
                client.create_stream(StreamName=stream_name, ShardCount=1)
                client.put_records(StreamName=stream_name, Records=data)

    # Peer service tests
    @mock_sqs
    @TracerTestCase.run_in_subprocess(env_overrides=dict(AWS_LAMBDA_FUNCTION_NAME="my-func"))
    def test_sqs_client_peer_service_in_lambda(self):
        """Test that peer.service tag is set for SQS when running in AWS Lambda"""
        sqs = self.session.create_client("sqs", region_name="us-east-1")

        sqs.list_queues()
        spans = self.get_spans()
        assert spans
        assert len(spans) == 1
        span = spans[0]
        # Should have peer.service set to sqs hostname
        assert span.get_tag("peer.service") == "sqs.us-east-1.amazonaws.com"

    @mock_s3
    @TracerTestCase.run_in_subprocess(env_overrides=dict(AWS_LAMBDA_FUNCTION_NAME="my-func"))
    def test_s3_client_peer_service_in_lambda(self):
        """Test that peer.service tag is set for S3 when running in AWS Lambda"""
        s3 = self.session.create_client("s3", region_name="us-east-1")

        # Test with bucket parameter
        s3.create_bucket(Bucket="test-bucket")
        spans = self.get_spans()
        assert spans
        assert len(spans) == 1
        span = spans[0]
        # Should have peer.service set to bucket-specific hostname
        assert span.get_tag("peer.service") == "test-bucket.s3.us-east-1.amazonaws.com"

    @mock_dynamodb
    @TracerTestCase.run_in_subprocess(env_overrides=dict(AWS_LAMBDA_FUNCTION_NAME="my-func"))
    def test_dynamodb_client_peer_service_in_lambda(self):
        """Test that peer.service tag is set for DynamoDB when running in AWS Lambda"""
        dynamodb = self.session.create_client("dynamodb", region_name="us-west-2")

        dynamodb.list_tables()
        spans = self.get_spans()
        assert spans
        assert len(spans) == 1
        span = spans[0]
        # Should have peer.service set to dynamodb hostname
        assert span.get_tag("peer.service") == "dynamodb.us-west-2.amazonaws.com"

    @mock_kinesis
    @TracerTestCase.run_in_subprocess(env_overrides=dict(AWS_LAMBDA_FUNCTION_NAME="my-func"))
    def test_kinesis_client_peer_service_in_lambda(self):
        """Test that peer.service tag is set for Kinesis when running in AWS Lambda"""
        kinesis = self.session.create_client("kinesis", region_name="us-east-1")

        kinesis.list_streams()
        spans = self.get_spans()
        assert spans
        assert len(spans) == 1
        span = spans[0]
        # Should have peer.service set to kinesis hostname
        assert span.get_tag("peer.service") == "kinesis.us-east-1.amazonaws.com"

    @mock_sns
    @TracerTestCase.run_in_subprocess(env_overrides=dict(AWS_LAMBDA_FUNCTION_NAME="my-func"))
    def test_sns_client_peer_service_in_lambda(self):
        """Test that peer.service tag is set for SNS when running in AWS Lambda"""
        sns = self.session.create_client("sns", region_name="us-west-2")

        sns.list_topics()
        spans = self.get_spans()
        assert spans
        assert len(spans) == 1
        span = spans[0]
        # Should have peer.service set to sns hostname
        assert span.get_tag("peer.service") == "sns.us-west-2.amazonaws.com"

    @mock_events
    @TracerTestCase.run_in_subprocess(env_overrides=dict(AWS_LAMBDA_FUNCTION_NAME="my-func"))
    def test_eventbridge_client_peer_service_in_lambda(self):
        """Test that peer.service tag is set for EventBridge when running in AWS Lambda"""
        events = self.session.create_client("events", region_name="us-east-1")

        events.list_rules()
        spans = self.get_spans()
        assert spans
        assert len(spans) == 1
        span = spans[0]
        # Should have peer.service set to events hostname
        assert span.get_tag("peer.service") == "events.us-east-1.amazonaws.com"


_STATE_MACHINE_ARN = "arn:aws:states:us-west-2:000000000000:stateMachine:lincoln"
_TABLE_ARN = "arn:aws:dynamodb:us-east-1:123456789012:table/orders"
_FUNCTION_ARN = "arn:aws:lambda:us-east-1:123456789012:function:my-function"


@pytest.mark.parametrize(
    "endpoint_name,params,expected",
    [
        (
            "states",
            {"stateMachineArn": _STATE_MACHINE_ARN},
            {"statemachinearn": _STATE_MACHINE_ARN, "aws.step_functions.state_machine.arn": _STATE_MACHINE_ARN},
        ),
        # The legacy tag is always set, the new one only when the ARN is present and non-empty
        ("states", {"stateMachineArn": ""}, {"statemachinearn": "", "aws.step_functions.state_machine.arn": None}),
        ("states", {"executionArn": "arn"}, {"statemachinearn": "", "aws.step_functions.state_machine.arn": None}),
        (
            "kinesis",
            {"StreamName": "test", "StreamARN": "arn:aws:kinesis:us-east-1:000000000000:stream/test"},
            {"aws.kinesis.stream_name": "test", "aws.stream.arn": "arn:aws:kinesis:us-east-1:000000000000:stream/test"},
        ),
        ("kinesis", {"StreamName": "test", "StreamARN": ""}, {"aws.stream.arn": None}),
        ("kinesis", {"StreamName": "test"}, {"aws.stream.arn": None}),
        (
            "sqs",
            {"QueueUrl": "https://sqs.us-east-1.amazonaws.com/000000000000/Test"},
            {
                "aws.sqs.queue_name": "Test",
                "aws.sqs.queue.url": "https://sqs.us-east-1.amazonaws.com/000000000000/Test",
            },
        ),
        # Same condition as the queue name/account parsing: non-URL values are not tagged
        ("sqs", {"QueueUrl": "Test"}, {"aws.sqs.queue.url": None}),
        ("sqs", {"QueueName": "Test"}, {"aws.sqs.queue_name": "Test", "aws.sqs.queue.url": None}),
        (
            "sns",
            {"StreamARN": "arn", "QueueUrl": "https://sqs/0/q"},
            {"aws.stream.arn": None, "aws.sqs.queue.url": None},
        ),
        (
            "dynamodb",
            {"TableName": _TABLE_ARN},
            {"aws.table.arn": _TABLE_ARN, "aws.dynamodb.table_name": _TABLE_ARN, "tablename": _TABLE_ARN},
        ),
        ("dynamodb", {"TableName": "orders"}, {"aws.table.arn": None, "tablename": "orders"}),
        # Only a full table ARN counts: index ARNs, partial or malformed ARNs are not table identities
        ("dynamodb", {"TableName": _TABLE_ARN + "/index/by-date"}, {"aws.table.arn": None}),
        ("dynamodb", {"TableName": "arn:aws:dynamodb:us-east-1:123:table/orders"}, {"aws.table.arn": None}),
        ("dynamodb", {"TableName": "arn:aws:s3:us-east-1:123456789012:table/orders"}, {"aws.table.arn": None}),
        (
            "lambda",
            {"FunctionName": _FUNCTION_ARN},
            {"aws.function.arn": _FUNCTION_ARN, "functionname": _FUNCTION_ARN},
        ),
        # The qualifier stays part of the ARN, as in dd-trace-java
        ("lambda", {"FunctionName": _FUNCTION_ARN + ":prod"}, {"aws.function.arn": _FUNCTION_ARN + ":prod"}),
        ("lambda", {"FunctionName": "my-function"}, {"aws.function.arn": None, "functionname": "my-function"}),
        ("lambda", {"FunctionName": "my-function:prod"}, {"aws.function.arn": None}),
        ("lambda", {"FunctionName": "123456789012:function:my-function"}, {"aws.function.arn": None}),
        (
            "eventsv2",
            {"EventBusArn": "arn:aws:events:us-east-1:123456789012:event-busv2/my-bus/abcdefghijklmnopqrstuvwxy"},
            {
                "aws.event_bus.arn": (
                    "arn:aws:events:us-east-1:123456789012:event-busv2/my-bus/abcdefghijklmnopqrstuvwxy"
                ),
                "aws.event_bus.name": "my-bus",
            },
        ),
        (
            "eventsv2",
            {"EventBusArn": "arn:aws:events:us-east-1:123456789012:event-bus/legacy"},
            {
                "aws.event_bus.arn": "arn:aws:events:us-east-1:123456789012:event-bus/legacy",
                "aws.event_bus.name": None,
            },
        ),
        (
            "eventsv2",
            {"EventBusArn": "arn:aws:s3:us-east-1:123456789012:event-busv2/my-bus/abcdefghijklmnopqrstuvwxy"},
            {
                "aws.event_bus.arn": "arn:aws:s3:us-east-1:123456789012:event-busv2/my-bus/abcdefghijklmnopqrstuvwxy",
                "aws.event_bus.name": None,
            },
        ),
        ("eventsv2", {}, {"aws.event_bus.arn": None, "aws.event_bus.name": None}),
    ],
)
def test_add_api_param_span_tags_resource_identifiers(endpoint_name, params, expected):
    span = Span("test")
    aws._add_api_param_span_tags(span, endpoint_name, params)
    for tag, value in expected.items():
        assert span.get_tag(tag) == value, tag


@mock_stepfunctions
def test_stepfunctions_client_state_machine_arn(test_spans):
    # In-process moto, so this does not depend on localstack
    patch()
    # patch() is a no-op when an earlier test left botocore patched, so also reset any
    # submodule filter it left behind; otherwise Step Functions calls are not traced.
    patch_submodules(True)
    try:
        session = botocore.session.get_session()
        session.set_credentials(access_key="access-key", secret_key="secret-key")
        sf = session.create_client("stepfunctions", region_name="us-west-2")
        state_machine_arn = sf.create_state_machine(
            name="tagging",
            definition='{"StartAt": "HelloWorld","States": {"HelloWorld": {"Type": "Pass","End": true}}}',
            roleArn="arn:aws:iam::123456789012:role/DummyRole",
        )["stateMachineArn"]
        sf.describe_state_machine(stateMachineArn=state_machine_arn)
    finally:
        unpatch()

    spans = {span.get_tag("aws.operation"): span for span in test_spans.pop()}
    assert {"CreateStateMachine", "DescribeStateMachine"} <= spans.keys(), sorted(spans, key=str)
    describe_span = spans["DescribeStateMachine"]
    assert describe_span.get_tag("aws.step_functions.state_machine.arn") == state_machine_arn
    assert describe_span.get_tag("statemachinearn") == state_machine_arn
    # CreateStateMachine only carries the name, not the ARN
    assert spans["CreateStateMachine"].get_tag("aws.step_functions.state_machine.arn") is None


@mock_dynamodb
@mock_lambda
def test_dynamodb_and_lambda_client_arn_tags(test_spans):
    # In-process moto, so this does not depend on localstack. The resources do not exist; the
    # tags come from the request parameters, so the calls are allowed to fail.
    patch()
    patch_submodules(True)
    try:
        session = botocore.session.get_session()
        session.set_credentials(access_key="access-key", secret_key="secret-key")
        dynamodb = session.create_client("dynamodb", region_name="us-east-1")
        lamb = session.create_client("lambda", region_name="us-east-1")
        for call in (
            lambda: dynamodb.describe_table(TableName=_TABLE_ARN),
            lambda: dynamodb.describe_table(TableName="orders"),
            lambda: lamb.get_function(FunctionName=_FUNCTION_ARN),
            lambda: lamb.get_function(FunctionName="my-function"),
        ):
            with contextlib.suppress(botocore.exceptions.ClientError):
                call()
    finally:
        unpatch()

    # Only the four client spans matter; other spans (e.g. from credential or endpoint
    # resolution) can land in test_spans depending on the botocore version.
    spans = sorted(
        (span for span in test_spans.pop() if span.get_tag("aws_service") in ("dynamodb", "lambda")),
        key=lambda span: span.start_ns,
    )
    tags = [
        (span.get_tag("aws_service"), span.get_tag("aws.table.arn"), span.get_tag("aws.function.arn")) for span in spans
    ]
    assert tags == [
        ("dynamodb", _TABLE_ARN, None),
        ("dynamodb", None, None),
        ("lambda", None, _FUNCTION_ARN),
        ("lambda", None, None),
    ]
