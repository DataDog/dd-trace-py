import re


VULN_INSECURE_HASHING_TYPE = "WEAK_HASH"
VULN_WEAK_CIPHER_TYPE = "WEAK_CIPHER"
VULN_SQL_INJECTION = "SQL_INJECTION"
VULN_PATH_TRAVERSAL = "PATH_TRAVERSAL"
VULN_WEAK_RANDOMNESS = "WEAK_RANDOMNESS"
VULN_INSECURE_COOKIE = "INSECURE_COOKIE"
VULN_NO_HTTPONLY_COOKIE = "NO_HTTPONLY_COOKIE"
VULN_NO_SAMESITE_COOKIE = "NO_SAMESITE_COOKIE"
VULN_CMDI = "COMMAND_INJECTION"
VULN_HEADER_INJECTION = "HEADER_INJECTION"
VULN_UNVALIDATED_REDIRECT = "UNVALIDATED_REDIRECT"
VULN_CODE_INJECTION = "CODE_INJECTION"
VULN_XSS = "XSS"
# The backend and the other tracers only know UNTRUSTED_DESERIALIZATION; the constant name is historical.
VULN_UNTRUSTED_SERIALIZATION = "UNTRUSTED_DESERIALIZATION"
VULN_SSRF = "SSRF"
VULN_STACKTRACE_LEAK = "STACKTRACE_LEAK"

HEADER_NAME_VALUE_SEPARATOR = ": "
# Longer values are redacted without running the value pattern, which bounds its CPU and memory.
MAX_REDACTION_VALUE_LENGTH = 32_768

MD2_DEF = "md2"
MD4_DEF = "md4"
MD5_DEF = "md5"
SHA1_DEF = "sha1"
RIPEMD128_DEF = "ripemd128"
RIPEMD160_DEF = "ripemd160"
SHA224_DEF = "sha224"
SHA256_DEF = "sha256"
SHA512_224_DEF = "sha512_224"
SHA512_256_DEF = "sha512_256"
SHA3_224_DEF = "sha3_224"
SHA3_256_DEF = "sha3_256"

# Other accepted spellings of DD_IAST_WEAK_HASH_ALGORITHMS entries, lowercase, mapped to the canonical name.
WEAK_HASH_ALGORITHM_ALIASES: dict[str, str] = {
    "sha": SHA1_DEF,
    "sha-1": SHA1_DEF,
    "sha-224": SHA224_DEF,
    "sha-256": SHA256_DEF,
    "sha-512/224": SHA512_224_DEF,
    "sha512-224": SHA512_224_DEF,
    "sha-512/256": SHA512_256_DEF,
    "sha512-256": SHA512_256_DEF,
    "sha3-224": SHA3_224_DEF,
    "sha3-256": SHA3_256_DEF,
    "ripemd": RIPEMD160_DEF,
    "ripemd-160": RIPEMD160_DEF,
    "rmd160": RIPEMD160_DEF,
    "ripemd-128": RIPEMD128_DEF,
}

DES_DEF = "des"
BLOWFISH_DEF = "blowfish"
RC2_DEF = "rc2"
RC4_DEF = "rc4"
IDEA_DEF = "idea"
STACKTRACE_RE_DETECT = re.compile(r"Traceback \(most recent call last\):")
HTML_COMMENTS_TAGS_AND_ENTITIES_REMOVE = re.compile(r"<!--[\s\S]*?(?:-->|\Z)|<[^>]*(?:>|\Z)|&#\w+;")
HTML_TAGS_AND_ENTITIES_REMOVE = re.compile(r"<[^>]*(?:>|\Z)|&#\w+;")
HTML_ENTITIES_REMOVE = re.compile(r"&#\w+;")
STACKTRACE_FILE_LINE = re.compile(r"^File (.*?), line (\d+), in (.+)")
STACKTRACE_EXCEPTION_REGEX = re.compile(
    r"^(?P<exc>[A-Za-z_]\w*(?:Error|Exception|Interrupt|Fault|Warning))(?:\s*:.*)?$"
)

DEFAULT_WEAK_HASH_ALGORITHMS = {MD2_DEF, MD4_DEF, MD5_DEF, SHA1_DEF}

DEFAULT_WEAK_CIPHER_ALGORITHMS = {DES_DEF, BLOWFISH_DEF, RC2_DEF, RC4_DEF, IDEA_DEF}

DEFAULT_WEAK_RANDOMNESS_FUNCTIONS = {
    "random",
    "randint",
    "randrange",
    "choice",
    "shuffle",
    "betavariate",
    "gammavariate",
    "expovariate",
    "choices",
    "gauss",
    "uniform",
    "lognormvariate",
    "normalvariate",
    "paretovariate",
    "sample",
    "triangular",
    "vonmisesvariate",
    "weibullvariate",
    "randbytes",
}

DEFAULT_PATH_TRAVERSAL_FUNCTIONS = {
    "_io": {"open"},
    "io": {"open"},
    "glob": {"glob"},
    "os": {
        "mkdir",
        "remove",
        "rename",
        "rmdir",
        "listdir",
    },
    "posix": {
        "mkdir",
        "remove",
        "rename",
        "rmdir",
        "listdir",
    },
    "shutil": {
        "copy",
        "copytree",
        "move",
        "rmtree",
    },
    "tarfile": {"open"},
    "zipfile": {"ZipFile"},
}

DEFAULT_COMMAND_INJECTION_FUNCTIONS = {
    "subprocess": {"Popen", "Popen.wait", "run"},
    "os": {
        "system",
        "spawnl",
        "spawnlp",
        "spawnv",
        "spawnvp",
        "spawnvp",
    },
    "posix": {
        "system",
    },
}

DEFAULT_SSRF_FUNCTIONS = {
    "requests.api": {"get", "post", "put"},
    "urllib3": {
        "request",
    },
    "urllib3._request_methods": {
        "request",
    },
    "http.client": {
        "request",
    },
    "urllib.request": {
        "urlopen",
    },
    "webbrowser": {
        "open",
    },
    "aiohttp.client": {
        "get",
        "post",
        "put",
        "patch",
        "delete",
        "head",
        "options",
        "request",
        "ws_connect",
    },
}

DBAPI_SQLITE = "sqlite"
DBAPI_PSYCOPG = "psycopg"
DBAPI_MYSQL = "mysql"
DBAPI_MYSQLDB = "mysqldb"
DBAPI_PYMYSQL = "pymysql"
DBAPI_MARIADB = "mariadb"
DBAPI_INTEGRATIONS = (DBAPI_SQLITE, DBAPI_PSYCOPG, DBAPI_MYSQL, DBAPI_MYSQLDB, DBAPI_MARIADB, DBAPI_PYMYSQL)

DEFAULT_SOURCE_IO_FUNCTIONS = {
    "_io": {"read"},
}
