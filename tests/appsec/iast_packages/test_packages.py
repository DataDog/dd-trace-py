import importlib.metadata
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from ddtrace.appsec._iast._constants import IAST
from tests.utils import override_env


PYTHON_VERSION = sys.version_info[:2]

# Add modules in the denylist that must be tested anyway
if IAST.PATCH_MODULES in os.environ:
    os.environ[IAST.PATCH_MODULES] += IAST.SEP_MODULES + IAST.SEP_MODULES.join(
        ["moto", "moto[all]", "moto[ec2]", "moto[s3]"]
    )
else:
    os.environ[IAST.PATCH_MODULES] = IAST.SEP_MODULES.join(["moto", "moto[all]", "moto[ec2]", "moto[s3]"])


FILE_PATH = Path(__file__).resolve().parent
_INSIDE_ENV_RUNNER_PATH = os.path.join(FILE_PATH, "inside_env_runner.py")
_SUITESPEC_PATH = FILE_PATH.parent / "suitespec.yml"

_TRACK = os.environ.get("IAST_PACKAGES_TRACK", "pinned")
_GROUP = os.environ.get("IAST_PACKAGES_GROUP")

# Packages are partitioned into suitespec variants in tests/appsec/suitespec.yml so each variant
# gets its own locked virtualenv via tests/requirements_locks/ without interdependency clashes.
_PACKAGE_GROUPS = {
    "aws_sync": ("boto3", "botocore", "s3transfer", "jmespath"),
    "aws_async": ("s3fs", "fsspec"),
    "google_core": ("google-auth", "google-api-core"),
    "google_client": ("google-api-python-client",),
    "pydantic": ("pydantic", "pydantic-core", "annotated-types"),
    "cryptography": ("cryptography", "pynacl", "pyjwt", "asn1crypto", "pyasn1", "rsa"),
    "pyopenssl": ("pyopenssl",),
    "virtualenv": ("virtualenv",),
    "flask": ("flask",),
    "jinja": ("jinja2", "markupsafe"),
    "http_core": ("requests", "urllib3", "idna"),
    "http_clients": ("oauthlib", "requests-oauthlib", "requests-toolbelt", "azure-core"),
    "aio_libs": ("yarl", "multidict", "frozenlist", "aiosignal"),
    "html_xml": ("beautifulsoup4", "soupsieve", "lxml", "docutils", "openpyxl"),
    "pandas": ("pandas",),
    "scipy": ("scipy",),
    "grpcio": ("grpcio",),
    "typing_extensions": ("typing-extensions",),
    "leaves_pure": (
        "cachetools",
        "decorator",
        "distlib",
        "filelock",
        "importlib-resources",
        "isodate",
        "more-itertools",
        "platformdirs",
        "pyparsing",
        "six",
        "tomli",
        "tomlkit",
        "zipp",
    ),
    "leaves_tooling": ("iniconfig", "jsonschema", "psutil", "pygments", "setuptools"),
    "data_formats": ("attrs", "PyYAML", "sqlalchemy", "babel"),
}


def _flask_server(*args, **kwargs):
    """Lazily import flask_server so latest (import-only) variants don't need flask/requests/psutil."""
    from tests.appsec.appsec_utils import flask_server

    return flask_server(*args, **kwargs)


class PackageForTesting:
    name = ""
    import_name = ""
    package_version = ""
    expected_param = "test1234"
    expected_result1 = ""
    expected_result2 = ""
    test_import = True
    test_import_python_versions_to_skip = []
    test_e2e = True
    test_propagation = False
    expect_no_change = False

    def __init__(
        self,
        name,
        version,
        expected_param,
        expected_result1,
        expected_result2,
        test_import=True,
        skip_python_version=None,
        test_e2e=True,
        import_name=None,
        # A module name, or module:attribute to validate the submodule that defines the attribute.
        import_module_to_validate=None,
        test_propagation=False,
        fixme_propagation_fails=None,
        expect_no_change=False,
    ):
        self.name = name
        self.package_version = version
        self.test_import = test_import
        self.test_import_python_versions_to_skip = skip_python_version if skip_python_version else []
        self.test_e2e = test_e2e
        self.test_propagation = test_propagation
        self.fixme_propagation_fails = fixme_propagation_fails
        self.expect_no_change = expect_no_change

        if expected_param:
            self.expected_param = expected_param

        if expected_result1:
            self.expected_result1 = expected_result1

        if expected_result2:
            self.expected_result2 = expected_result2

        if import_name:
            self.import_name = import_name
        else:
            self.import_name = self.name

        if import_module_to_validate:
            self.import_module_to_validate = import_module_to_validate
        else:
            self.import_module_to_validate = self.import_name

    @property
    def url(self):
        return f"/{self.name}?package_param={self.expected_param}"

    @property
    def url_propagation(self):
        return f"/{self.name}_propagation?package_param={self.expected_param}"

    def __str__(self):
        return f"{self.name}=={self.package_version}"

    def __repr__(self):
        return f"{self.name}=={self.package_version}"

    @property
    def skip(self):
        for version in self.test_import_python_versions_to_skip:
            if version == PYTHON_VERSION:
                return True, f"{self.name} not yet compatible with Python {version}"
        return False, ""


# Top packages list imported from:
# https://pypistats.org/top
# https://hugovk.github.io/top-pypi-packages/

# pypular package is discarded because it is not a real top package
# wheel, importlib-metadata and pip is discarded because they are package to build projects
# colorama and awscli are terminal commands
_user_dir = os.path.expanduser("~")
_PACKAGES = [
    PackageForTesting("asn1crypto", "1.5.1", "", "Ok", "", import_module_to_validate="asn1crypto.core"),
    PackageForTesting(
        "attrs",
        "23.2.0",
        "Bruce Dickinson",
        {"age": 65, "name": "Bruce Dickinson"},
        "",
        import_module_to_validate="attr.validators",
        test_propagation=True,
    ),
    PackageForTesting(
        "azure-core",
        "1.30.1",
        "",
        "",
        "",
        test_e2e=False,
        import_name="azure",
        import_module_to_validate="azure.core.settings",
    ),
    PackageForTesting(
        "beautifulsoup4",
        "4.12.3",
        "<html></html>",
        "",
        "",
        import_name="bs4",
        test_propagation=True,
        fixme_propagation_fails=True,
    ),
    PackageForTesting(
        "boto3",
        "1.34.110",
        "",
        "",
        "",
        test_e2e=False,
        import_module_to_validate="boto3.session",
    ),
    PackageForTesting("botocore", "1.34.110", "", "", "", test_e2e=False),
    ## Skip due to cffi added to the denylist
    # PackageForTesting(
    #     "cffi", "1.16.0", "", 30, "", import_module_to_validate="cffi.model", extras=[("setuptools", "72.1.0")]
    # ),
    ## Skip due to certifi added to the denylist
    # PackageForTesting(
    #     "certifi", "2024.2.2", "", "The path to the CA bundle is", "", import_module_to_validate="certifi.core"
    # ),
    ## Skip due to charset-normalizer added to the denylist
    # PackageForTesting(
    #     "charset-normalizer",
    #     "3.3.2",
    #     "my-bytes-string",
    #     "my-bytes-string",
    #     "",
    #     import_name="charset_normalizer",
    #     import_module_to_validate="charset_normalizer.api",
    #     test_propagation=True,
    #     fixme_propagation_fails=True,
    # ),
    ## Skip due to click added to the denylist
    # PackageForTesting("click", "8.1.7", "", "Hello World!\nHello World!\n", "",
    # import_module_to_validate="click.core"),
    PackageForTesting(
        "cryptography",
        "42.0.7",
        "This is a secret message.",
        "This is a secret message.",
        "",
        # cryptography>=51.0.0 moved Fernet to Rust, leaving cryptography.fernet as a thin re-export stub.
        import_module_to_validate="cryptography.x509.base",
        test_propagation=True,
        fixme_propagation_fails=False,
    ),
    PackageForTesting(
        "distlib", "0.3.8", "", "Name: example-package\nVersion: 0.1", "", import_module_to_validate="distlib.util"
    ),
    ## Skip due to docopt added to the denylist
    # PackageForTesting(
    #     "exceptiongroup",
    #     "1.2.1",
    #     "foobar",
    #     "ValueError: First error with foobar\nTypeError: Second error with foobar",
    #     "",
    #     import_module_to_validate="exceptiongroup._formatting",
    #     test_propagation=True,
    # ),
    PackageForTesting(
        "filelock",
        "3.14.0",
        "foobar",
        "Lock acquired for file: foobar",
        "",
        import_module_to_validate="filelock:BaseFileLock",
    ),
    PackageForTesting("flask", "2.3.3", "", "", "", test_e2e=False, import_module_to_validate="flask.app"),
    PackageForTesting("fsspec", "2024.5.0", "", "/", ""),
    PackageForTesting(
        "google-auth",
        "2.35.0",
        "",
        "",
        "",
        test_import=False,
        import_name="google.auth.crypt.rsa",
        import_module_to_validate="google.auth.crypt.rsa",
        expect_no_change=True,
    ),
    PackageForTesting(
        "google-api-core",
        "2.22.0",
        "",
        "",
        "",
        test_import=False,
        import_name="google",
        import_module_to_validate="google.auth.iam",
        test_e2e=True,
    ),
    PackageForTesting(
        "google-api-python-client",
        "2.111.0",
        "",
        "",
        "",
        import_name="googleapiclient",
        import_module_to_validate="googleapiclient.discovery",
    ),
    PackageForTesting(
        "idna",
        "3.6",
        "xn--eckwd4c7c.xn--zckzah",
        "ドメイン.テスト",
        "xn--eckwd4c7c.xn--zckzah",
        import_module_to_validate="idna.codec",
        test_propagation=True,
        fixme_propagation_fails=True,
    ),
    PackageForTesting(
        "importlib-resources",
        "6.4.0",
        "foobar",
        "Content of foobar:\nThis is the default content of the file.",
        "",
        import_name="importlib_resources",
        import_module_to_validate="importlib_resources.readers",
    ),
    PackageForTesting(
        "isodate",
        "0.6.1",
        "2023-06-15T13:45:30",
        "Parsed date and time: 2023-06-15 13:45:30",
        "",
        import_module_to_validate="isodate.duration",
    ),
    ## Skip due to itsdangerous added to the denylist
    # PackageForTesting(
    #     "itsdangerous",
    #     "2.2.0",
    #     "foobar",
    #     "Signed value: foobar.generated_signature\nUnsigned value: foobar",
    #     "",
    #     import_module_to_validate="itsdangerous.serializer",
    # ),
    PackageForTesting(
        "jinja2",
        "3.1.4",
        "foobar",
        "Hello, foobar!",
        "",
        import_module_to_validate="jinja2.compiler",
        test_propagation=True,
        fixme_propagation_fails=True,
    ),
    PackageForTesting("jmespath", "1.0.1", "", "Seattle", "", import_module_to_validate="jmespath.functions"),
    PackageForTesting(
        "jsonschema",
        "4.22.0",
        "Bruce Dickinson",
        {
            "data": {"age": 65, "name": "Bruce Dickinson"},
            "schema": {
                "properties": {"age": {"type": "number"}, "name": {"type": "string"}},
                "required": ["name", "age"],
                "type": "object",
            },
            "validation": "successful",
        },
        "",
    ),
    PackageForTesting(
        "markupsafe",
        "2.1.5",
        "<script>alert('XSS')</script>",
        "Hello, &lt;script&gt;alert(&#39;XSS&#39;)&lt;/script&gt;!",
        "",
    ),
    PackageForTesting(
        "lxml",
        "6.1.3" if PYTHON_VERSION >= (3, 15) else "6.0.2",
        "<root><element>foobar</element></root>",
        "Element text: foobar",
        "",
        import_name="lxml.etree",
        import_module_to_validate="lxml.doctestcompare",
        test_propagation=True,
        fixme_propagation_fails=True,
    ),
    PackageForTesting(
        "more-itertools",
        "10.2.0",
        "1,2,3,4,5,6",
        "Chunked sequence: [[1, 2], [3, 4], [5, 6]]",
        "",
        import_name="more_itertools",
        import_module_to_validate="more_itertools.more",
    ),
    PackageForTesting(
        "multidict",
        "6.0.5",
        "key1=value1",
        "MultiDict contents: {'key1': 'value1'}",
        "",
        import_module_to_validate="multidict._multidict_py",
        # multidict's written in C
        test_propagation=False,
    ),
    ## Skip due to numpy added to the denylist
    # Python 3.12 fails in all steps with "import error" when import numpy
    # PackageForTesting(
    #     "numpy",
    #     "1.24.4",
    #     "9 8 7 6 5 4 3",
    #     [3, 4, 5, 6, 7, 8, 9],
    #     5,
    #     skip_python_version=[(3, 12)],
    #     import_module_to_validate="numpy.core._internal",
    # ),
    PackageForTesting(
        "oauthlib",
        "3.2.2",
        "my-client-id",
        "OAuth2 client created with client ID: my-client-id",
        "",
        import_module_to_validate="oauthlib.common",
    ),
    PackageForTesting(
        "openpyxl", "3.1.2", "foobar", "Written value: foobar", "", import_module_to_validate="openpyxl.chart.axis"
    ),
    ## Skip due to packaging added to the denylist
    # PackageForTesting(
    #     "packaging",
    #     "24.0",
    #     "",
    #     {"is_version_valid": True, "requirement": "example-package>=1.0.0",
    #     "specifier": ">=1.0.0", "version": "1.2.3"},
    #     "",
    # ),
    PackageForTesting(
        "pandas", "3.1.0" if PYTHON_VERSION >= (3, 15) else "2.3.3", "foobar", "Written value: foobar", ""
    ),
    PackageForTesting(
        "platformdirs",
        "4.2.2",
        "foobar-app",
        "User data directory for foobar-app: %s/.local/share/foobar-app" % _user_dir,
        "",
        import_module_to_validate="platformdirs.unix",
        test_propagation=False,
    ),
    ## Skip due to pluggy added to the denylist
    # PackageForTesting(
    #     "pluggy",
    #     "1.5.0",
    #     "foobar",
    #     "Hook result: Plugin received: foobar",
    #     "",
    #     import_module_to_validate="pluggy._hooks",
    # ),
    PackageForTesting(
        "pyasn1",
        "0.6.0",
        "Bruce Dickinson",
        {"decoded_age": 65, "decoded_name": "Bruce Dickinson"},
        "",
        import_module_to_validate="pyasn1.codec.native.decoder",
        test_propagation=True,
        fixme_propagation_fails=True,
    ),
    ## Skip due to pygments added to the denylist
    # PackageForTesting("pycparser", "2.22", "", "", ""),
    # Pydantic 2.14 adds Python 3.15 support; preserve the older baseline on earlier interpreters.
    PackageForTesting(
        "pydantic",
        "2.14.1" if PYTHON_VERSION >= (3, 15) else "2.12.5",
        '{"name": "foobar", "description": "A test item"}',
        "Validated item: name=foobar, description=A test item",
        "",
    ),
    # Keep this pin aligned with the pydantic-core version required by Pydantic above.
    PackageForTesting(
        "pydantic-core",
        "2.50.1" if PYTHON_VERSION >= (3, 15) else "2.41.5",
        "",
        "",
        "",
        test_e2e=False,
        import_name="pydantic_core",
        import_module_to_validate="pydantic_core.core_schema",
    ),
    ## Skip due to python-dateutil added to the denylist
    # PackageForTesting(
    #     "python-dateutil",
    #     "2.8.2",
    #     "Sat Oct 11 17:13:46 UTC 2003",
    #     "Sat, 11 Oct 2003 17:13:46 GMT",
    #     "And the Easter of that year is: 2004-04-11",
    #     import_name="dateutil",
    #     import_module_to_validate="dateutil.relativedelta",
    # ),
    ## Disabled: import, E2E, and propagation checks are all disabled (0.0.5 validates APPSEC-55240)
    # PackageForTesting(
    #     "python-multipart",
    #     "0.0.5",  # this version validates APPSEC-55240 issue, don't upgrade it
    #     "multipart/form-data; boundary=d8b5635eb590e078a608e083351288a0",
    #     "d8b5635eb590e078a608e083351288a0",
    #     "",
    #     import_module_to_validate="multipart.multipart",
    #     # This test is failing in CI with the latest version
    #     test_import=False,
    #     test_e2e=False,
    #     test_propagation=False,
    # ),
    ## Skip due to pytz added to the denylist
    # PackageForTesting(
    #     "pytz",
    #     "2024.1",
    #     "America/New_York",
    #     "Current time in America/New_York: replaced_time",
    #     "",
    # ),
    PackageForTesting(
        "PyYAML",
        "6.0.3",
        '{"a": 1, "b": {"c": 3, "d": 4}}',
        {"a": 1, "b": {"c": 3, "d": 4}},
        "a: 1\nb:\n  c: 3\n  d: 4\n",
        import_name="yaml",
        import_module_to_validate="yaml.resolver",
        test_propagation=True,
        fixme_propagation_fails=True,
    ),
    PackageForTesting(
        "requests",
        "2.31.0",
        "",
        "",
        "",
    ),
    PackageForTesting(
        "rsa",
        "4.9",
        "Bruce Dickinson",
        {"decrypted_message": "Bruce Dickinson", "message": "Bruce Dickinson"},
        "",
        import_module_to_validate="rsa.pkcs1",
        test_propagation=True,
        fixme_propagation_fails=True,
    ),
    PackageForTesting(
        "sqlalchemy",
        "2.0.44",
        "Bruce Dickinson",
        {"age": 65, "id": 1, "name": "Bruce Dickinson"},
        "",
        import_module_to_validate="sqlalchemy.orm.session",
        test_propagation=True,
    ),
    PackageForTesting("s3fs", "2024.5.0", "", "", "", import_module_to_validate="s3fs.core"),
    PackageForTesting(
        "s3transfer",
        "0.10.1",
        "",
        "",
        "",
    ),
    # # TODO: Test import fails with
    # #   AttributeError: partially initialized module 'setuptools' has no
    # #   attribute 'dist' (most likely due to a circular import)
    PackageForTesting(
        "setuptools",
        "70.0.0",
        "",
        {"description": "An example package", "name": "example_package"},
        "",
        test_import=False,
    ),
    PackageForTesting(
        "tomli",
        "2.0.1",
        "key = 'value'",
        "Parsed TOML data: {'key': 'value'}",
        "",
        import_module_to_validate="tomli._parser",
        # This test is failing in CI with the latest version
        test_import=False,
        test_propagation=False,
    ),
    PackageForTesting(
        "tomlkit",
        "0.12.5",
        "key = 'value'",
        "Parsed TOML data: {'key': 'value'}",
        "",
        import_module_to_validate="tomlkit.items",
    ),
    ## Skip due to tqdm added to the denylist
    # PackageForTesting("tqdm", "4.66.4", "", "", "", test_e2e=False, import_module_to_validate="tqdm.std"),
    # Python 3.9 fail with ImportError: cannot import name 'get_host' from 'urllib3.util.url'
    PackageForTesting(
        "urllib3",
        "2.1.0",
        "https://www.datadoghq.com/",
        ["https", None, "www.datadoghq.com", None, "/", None, None],
        "www.datadoghq.com",
        skip_python_version=[(3, 9)],
    ),
    PackageForTesting(
        "virtualenv",
        "20.26.2",
        "myenv",
        "Virtual environment created at replaced_path\nContents of replaced_path: replaced_contents",
        "",
        import_module_to_validate="virtualenv.activation.activator",
    ),
    # These show an issue in astunparse ("FormattedValue has no attribute values")
    # so we use ast.unparse which is only 3.9
    PackageForTesting(
        "soupsieve",
        "2.5",
        "<div><p>Example paragraph</p></div>",
        "Found 1 paragraph(s): Example paragraph",
        "",
        import_module_to_validate="soupsieve.css_match",
        test_propagation=True,
        fixme_propagation_fails=True,
    ),
    ## Skip due to werkzeug added to the denylist
    # PackageForTesting(
    #     "werkzeug",
    #     "3.0.3",
    #     "your-password",
    #     "Original password: your-password\nHashed password: replaced_hashed\nPassword match: True",
    #     "",
    #     import_module_to_validate="werkzeug.http",
    # ),
    PackageForTesting(
        "yarl",
        "1.9.4",
        "https://example.com/path?query=param",
        "Original URL: https://example.com/path?query=param\nScheme: https\nHost:"
        + " example.com\nPath: /path\nQuery: <MultiDictProxy('query': 'param')>\n",
        "",
        import_module_to_validate="yarl._url",
        test_propagation=True,
        fixme_propagation_fails=True,
    ),
    ## Skip due to zipp added to the denylist
    PackageForTesting(
        "zipp",
        "3.18.2",
        "example.zip",
        "Contents of example.zip: ['example.txt']",
        "",
    ),
    ## Skip due to typing-extensions added to the denylist
    PackageForTesting(
        "typing-extensions",
        "4.16.0" if PYTHON_VERSION >= (3, 15) else "4.11.0",
        "",
        "",
        "",
        import_name="typing_extensions",
        test_e2e=False,
    ),
    PackageForTesting(
        "six",
        "1.16.0",
        "",
        "We're in Python 3",
        "",
    ),
    ## Skip due to pillow added to the denylist
    # PackageForTesting(
    #     "pillow",
    #     "10.3.0",
    #     "Hello, Pillow!",
    #     "Image correctly generated",
    #     "",
    #     import_name="PIL.Image",
    # ),
    ## Disabled: import, E2E, and propagation checks are all disabled
    # PackageForTesting(
    #     "aiobotocore", "2.26.0", "", "", "", test_e2e=False, test_import=False, import_name="aiobotocore.session"
    # ),
    PackageForTesting(
        "pyjwt",
        "2.8.0",
        "username123",
        "Encoded JWT: replaced_token\nDecoded payload: {'user': 'username123'}",
        "",
        import_name="jwt",
    ),
    ## Skip due to pyarrow added to the denylist
    # PackageForTesting(
    #     "wrapt",
    #     "1.16.0",
    #     "some-value",
    #     "Function executed with param: some-value",
    #     "",
    #     test_propagation=True,
    # ),
    PackageForTesting(
        "cachetools",
        "5.3.3",
        "some-key",
        "Computed value for some-key\nCached value for some-key: Computed value for some-key",
        "",
        test_propagation=False,
    ),
    PackageForTesting(
        "docutils",
        "0.22.3",
        "Hello, **world**!",
        "Conversion successful!",
        "",
        test_propagation=True,
        fixme_propagation_fails=True,
    ),
    ## TODO: https://datadoghq.atlassian.net/browse/APPSEC-53659
    ## Disabled due to a bug in CI:
    ## >           assert content["result1"].startswith(package.expected_result1)
    ## E           assert False
    ## E            +  where False = <built-in method startswith of str object at 0x7f223bc9d240>("Table data: {'column1': {0: 'some-value'}, 'column2': {0: 1}}")  # noqa: E501
    ## E            +    where <built-in method startswith of str object at 0x7f223bc9d240> = 'Error: numpy.dtype size changed, may indicate binary incompatibility. Expected 96 from C header, got 88 from PyObject'.startswith  # noqa: E501
    ## E            +    and   "Table data: {'column1': {0: 'some-value'}, 'column2': {0: 1}}" = pyarrow==16.1.0: .expected_result1  # noqa: E501
    # PackageForTesting(
    #     "pyarrow",
    #     "16.1.0",
    #     "some-value",
    #     "Table data: {'column1': {0: 'some-value'}, 'column2': {0: 1}}",
    #     "",
    #     extras=[("pandas", "1.1.5")],
    #     skip_python_version=[(3, 12)],  # pandas 1.1.5 does not work with Python 3.12
    # ),
    PackageForTesting("requests-oauthlib", "2.0.0", "", "", "", test_e2e=False, import_name="requests_oauthlib"),
    PackageForTesting(
        "pyparsing",
        "3.1.2",
        "123-456-7890",
        "Parsed phone number: ['123', '456', '7890']",
        "",
        test_propagation=True,
        fixme_propagation_fails=True,
    ),
    # TODO: e2e implemented but fails unpatched: "RateLimiter object has no attribute _is_allowed"
    # PackageForTesting(
    #     "aiohttp",
    #     "3.9.5",
    #     "https://example.com",
    #     "foobar",
    #     "",
    #     test_e2e=False,
    # ),
    PackageForTesting(
        "scipy",
        "1.18.1" if PYTHON_VERSION >= (3, 15) else "1.16.3",
        "1,2,3,4,5",
        "Mean: 3.0, Standard Deviation: 1.581",
        "",
        import_name="scipy.special",
    ),
    PackageForTesting(
        "iniconfig",
        "2.0.0",
        "test1234",
        "Parsed INI data: {'section': [('key', 'test1234')]}",
        "",
        test_propagation=False,
    ),
    PackageForTesting("psutil", "5.9.8", "cpu", "CPU Usage: replaced_usage", ""),
    PackageForTesting(
        "frozenlist",
        "1.4.1",
        "1,2,3",
        "Original list: <FrozenList(frozen=True, [1, 2, 3])> Attempt to modify frozen list!",
        "",
    ),
    PackageForTesting(
        "aiosignal",
        "1.4.0",
        "test_value",
        "Signal handlers results: [('Handler 1 called', None), ('Handler 2 called', None)]",
        "",
        test_e2e=False,
    ),
    PackageForTesting(
        "pygments",
        "2.18.0",
        "print('Hello, world!')",
        '<div class="highlight"><pre><span></span><span class="nb">print</span><span class="p">'
        '(</span><span class="s1">&#39;Hello, world!&#39;</span><span class="p">)</span>\n</pre></div>\n',
        "",
        test_propagation=True,
        fixme_propagation_fails=True,
    ),
    PackageForTesting(
        "grpcio",
        "1.84.1" if PYTHON_VERSION >= (3, 15) else "1.76.0",
        "",
        "",
        "",
        test_e2e=False,
        import_name="grpc",
    ),
    PackageForTesting(
        "pyopenssl",
        "24.1.0",
        "example.com",
        "Certificate: replaced_cert; Private Key: replaced_priv_key",
        "",
        import_name="OpenSSL.SSL",
    ),
    ## Skip due to pyarrow added to the denylist
    # PackageForTesting(
    #     "moto[s3]",
    #     "5.0.11",
    #     "some_bucket",
    #     "right_result",
    #     "",
    #     import_name="moto.s3.models",
    #     test_e2e=True,
    #     extras=[("boto3", "1.34.143")],
    # ),
    PackageForTesting("decorator", "5.1.1", "World", "Decorated result: Hello, World!", ""),
    # TODO: e2e implemented but fails unpatched: "RateLimiter object has no attribute _is_allowed"
    PackageForTesting(
        "requests-toolbelt", "1.0.0", "test_value", "", "", import_name="requests_toolbelt", test_e2e=False
    ),
    PackageForTesting(
        "pynacl",
        "1.5.0",
        "Hello, World!",
        "Key: replaced_key; Encrypted: replaced_encrypted; Decrypted: Hello, World!",
        "",
        import_name="nacl.utils",
        test_propagation=True,
        fixme_propagation_fails=True,
    ),
    PackageForTesting(
        "annotated-types",
        "0.7.0",
        "15",
        "Processed value: 15",
        "",
        import_name="annotated_types",
    ),
    PackageForTesting(
        "babel",
        "2.17.0",
        "15",
        "other",
        "",
        test_import=False,
        test_propagation=True,
    ),
]


def _selected_packages():
    # Sort by name so it's easier to infer the progress of the tests
    packages = sorted(_PACKAGES, key=lambda x: x.name)
    if _GROUP:
        if _GROUP not in _PACKAGE_GROUPS:
            raise ValueError(f"Unknown IAST_PACKAGES_GROUP={_GROUP!r}; expected one of {sorted(_PACKAGE_GROUPS)}")
        selected = set(_PACKAGE_GROUPS[_GROUP])
        packages = [p for p in packages if p.name in selected]
    if _TRACK == "latest":
        packages = [p for p in packages if p.test_import]
    return packages


PACKAGES = _selected_packages()


def _suitespec_groups(suite_name):
    content = _SUITESPEC_PATH.read_text()
    pattern = re.compile(rf"^\s*-\s+name:\s+{re.escape(suite_name)}:([A-Za-z0-9_]+)\s*$", re.MULTILINE)
    return set(pattern.findall(content))


def test_package_groups_cover_all_packages():
    declared = {p.name for p in _PACKAGES}
    grouped = [name for names in _PACKAGE_GROUPS.values() for name in names]
    assert len(grouped) == len(set(grouped)), "Duplicate package found across _PACKAGE_GROUPS"
    assert set(grouped) == declared, (
        f"_PACKAGE_GROUPS mismatch: missing={sorted(declared - set(grouped))}, extra={sorted(set(grouped) - declared)}"
    )

    pinned_suitespec = _suitespec_groups("appsec_iast_packages")
    assert pinned_suitespec == set(_PACKAGE_GROUPS), (
        f"suitespec appsec_iast_packages groups mismatch: "
        f"missing={sorted(set(_PACKAGE_GROUPS) - pinned_suitespec)}, "
        f"extra={sorted(pinned_suitespec - set(_PACKAGE_GROUPS))}"
    )

    import_packages = {p.name for p in _PACKAGES if p.test_import}
    expected_latest_groups = {group for group, names in _PACKAGE_GROUPS.items() if set(names) & import_packages}
    latest_suitespec = _suitespec_groups("appsec_iast_packages_latest")
    assert latest_suitespec == expected_latest_groups, (
        f"suitespec appsec_iast_packages_latest groups mismatch: "
        f"missing={sorted(expected_latest_groups - latest_suitespec)}, "
        f"extra={sorted(latest_suitespec - expected_latest_groups)}"
    )


def _assert_pinned_version(package):
    if _TRACK != "pinned":
        return
    installed = importlib.metadata.version(package.name)
    # Strip PEP 440 local version suffixes (e.g. +dd.repackaging.<id> from internal wheel mirrors).
    installed_public = installed.split("+", 1)[0]
    assert installed_public == package.package_version, (
        f"Installed {package.name}=={installed} does not match _PACKAGES pin {package.package_version}; "
        "keep tests/appsec/suitespec.yml and _PACKAGES in sync"
    )


def _assert_results(response, package):
    assert response.status_code == 200
    content = json.loads(response.content)
    if type(content["param"]) in (str, bytes):
        assert content["param"].startswith(package.expected_param)
    else:
        assert content["param"] == package.expected_param

    if type(content["result1"]) in (str, bytes):
        assert content["result1"].startswith(str(package.expected_result1))
    else:
        assert content["result1"] == package.expected_result1

    if type(content["result2"]) in (str, bytes):
        assert content["result2"].startswith(str(package.expected_result2))
    else:
        assert content["result2"] == package.expected_result2


def _assert_propagation_results(response, package):
    assert response.status_code == 200
    content = json.loads(response.content)
    result_ok = content["result1"] == "OK"
    if package.fixme_propagation_fails is not None:
        if result_ok:
            if package.fixme_propagation_fails:  # For packages that are reliably failing
                pytest.xfail(
                    "FIXME: Test passed unexpectedly, consider changing to fixme_propagation_fails=False for package %s"
                    % package.name
                )
            else:
                pytest.xfail("FIXME: Test passed unexpectedly for package %s" % package.name)
        else:
            # result not OK, so propagation is not yet working for the package
            pytest.xfail("FIXME: Test failed expectedly for package %s" % package.name)

    if not result_ok:
        print(f"Error: incorrect result from propagation endpoint for package {package.name}: {content}")
        print("Add the fixme_propagation_fail=True argument to the test dictionary entry or fix it")

    assert result_ok


# Use a dedicated port so these tests don't conflict with other tests using the flask server.
_TEST_PORT = 8010

NUM_TEST = 0


@pytest.mark.parametrize(
    "package",
    [package for package in PACKAGES],
    ids=lambda package: f"{package.name}-{_TRACK}",
)
def test_packages_not_patched(package):
    global NUM_TEST
    NUM_TEST += 1

    should_skip, reason = package.skip
    if should_skip:
        pytest.skip(reason)
        return

    _assert_pinned_version(package)
    print(f"===============> Testing unpatched ({_TRACK}): {package.name}, test {NUM_TEST}/{len(PACKAGES) * 2}")

    if package.test_import:
        cmdlist = [sys.executable, _INSIDE_ENV_RUNNER_PATH, "unpatched", package.import_module_to_validate]
        result = subprocess.run(cmdlist, capture_output=True, text=True)
        assert result.returncode == 0, (
            f"Test unpatched import failed for package {package.name} ({_TRACK}):\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )

    if _TRACK != "latest" and package.test_e2e:
        with _flask_server(
            python_cmd=sys.executable,
            iast_enabled="false",
            tracer_enabled="true",
            remote_configuration_enabled="false",
            token=None,
            port=_TEST_PORT,
        ) as context:
            _, client, pid = context
            response = client.get(package.url)
            _assert_results(response, package)


@pytest.mark.parametrize(
    "package",
    [package for package in PACKAGES],
    ids=lambda package: f"{package.name}-{_TRACK}",
)
def test_packages_patched(package):
    global NUM_TEST
    NUM_TEST += 1

    should_skip, reason = package.skip
    if should_skip:
        pytest.skip(reason)
        return

    _assert_pinned_version(package)
    print(f"===============> Testing patched ({_TRACK}): {package.name}, test {NUM_TEST}/{len(PACKAGES) * 2}")

    if package.test_import:
        # TODO: create fixtures with exported patched code and compare it with the generated in the test
        # (only for non-latest versions)
        with override_env({"DD_IAST_ENABLED": "true"}):
            cmdlist = [
                sys.executable,
                _INSIDE_ENV_RUNNER_PATH,
                "patched",
                package.import_module_to_validate,
                "True" if package.expect_no_change else "False",
            ]
            result = subprocess.run(cmdlist, capture_output=True, text=True)
            assert result.returncode == 0, (
                f"Test patched import failed for package {package.name} ({_TRACK}):\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )

    if _TRACK != "latest" and (package.test_e2e or package.test_propagation):
        with _flask_server(
            python_cmd=sys.executable,
            iast_enabled="true",
            remote_configuration_enabled="false",
            token=None,
            port=_TEST_PORT,
            # assert_debug=True,  # DEV: uncomment to debug propagation
            # manual_propagation=True,  # DEV: uncomment to debug propagation
        ) as context:
            _, client, pid = context

            if package.test_e2e:
                response = client.get(package.url)
                _assert_results(response, package)

            if package.test_propagation:
                response = client.get(package.url_propagation)
                _assert_propagation_results(response, package)
