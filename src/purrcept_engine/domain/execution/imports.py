"""声明行动可导入的模块与成员，供源码预检、隔离 Worker 和工具说明共用。

清单只含名字，宿主生成说明时不加载这些库。Worker 按清单逐项构造受限对象，
不能直接交出原模块，否则 fnmatch.os 等间接依赖也会变成行动入口。
world 的同伴名称取决于本次冻结目录，由 Worker 在调用时核对。
"""

from types import MappingProxyType

MODULE_MEMBERS = MappingProxyType(
    {
        "asyncio": "gather sleep wait_for as_completed TimeoutError",
        "textwrap": "wrap fill shorten dedent indent TextWrapper",
        "string": (
            "ascii_letters ascii_lowercase ascii_uppercase digits hexdigits octdigits "
            "punctuation printable whitespace capwords Template"
        ),
        "difflib": (
            "SequenceMatcher Differ get_close_matches unified_diff context_diff ndiff restore "
            "diff_bytes"
        ),
        "fnmatch": "fnmatch fnmatchcase filter translate",
        "unicodedata": (
            "lookup name decimal digit numeric category bidirectional combining east_asian_width "
            "mirrored decomposition normalize is_normalized unidata_version"
        ),
        "csv": (
            "reader DictReader Sniffer Error QUOTE_MINIMAL QUOTE_ALL QUOTE_NONNUMERIC QUOTE_NONE"
        ),
        "tomllib": "loads TOMLDecodeError",
        "html": "escape unescape",
        "re": (
            "compile escape findall finditer fullmatch match search split sub subn error ASCII "
            "IGNORECASE LOCALE MULTILINE DOTALL UNICODE VERBOSE"
        ),
        "json": "dumps loads JSONDecodeError",
        "base64": (
            "b64encode b64decode urlsafe_b64encode urlsafe_b64decode b16encode b16decode "
            "b32encode b32decode b85encode b85decode"
        ),
        "binascii": (
            "hexlify unhexlify a2b_hex b2a_hex a2b_base64 b2a_base64 crc32 crc_hqx Error Incomplete"
        ),
        "collections": "Counter defaultdict deque OrderedDict ChainMap",
        "itertools": (
            "accumulate batched chain combinations combinations_with_replacement compress count "
            "cycle dropwhile filterfalse groupby islice pairwise permutations product repeat "
            "starmap takewhile tee zip_longest"
        ),
        "functools": "reduce partial cache lru_cache cmp_to_key",
        "bisect": "bisect bisect_left bisect_right insort insort_left insort_right",
        "heapq": "heapify heappush heappop heappushpop heapreplace merge nlargest nsmallest",
        "copy": "copy deepcopy",
        "datetime": "date datetime time timedelta timezone UTC MINYEAR MAXYEAR",
        "calendar": (
            "Calendar monthrange monthcalendar weekday isleap leapdays timegm month_name "
            "month_abbr day_name day_abbr MONDAY TUESDAY WEDNESDAY THURSDAY FRIDAY SATURDAY "
            "SUNDAY"
        ),
        "math": (
            "acos acosh asin asinh atan atan2 atanh ceil comb copysign cos cosh degrees dist e "
            "erf erfc exp exp2 expm1 fabs factorial floor fmod frexp fsum gamma gcd hypot inf "
            "isclose isfinite isinf isnan isqrt lcm ldexp lgamma log log10 log1p log2 modf nan "
            "nextafter perm pi pow prod radians remainder sin sinh sqrt tan tanh tau trunc ulp"
        ),
        "statistics": (
            "mean fmean geometric_mean harmonic_mean median median_low median_high "
            "median_grouped mode multimode quantiles pstdev pvariance stdev variance correlation "
            "covariance linear_regression NormalDist StatisticsError"
        ),
        "decimal": (
            "Decimal Context getcontext setcontext localcontext DecimalException "
            "InvalidOperation DivisionByZero Overflow Underflow Inexact Rounded Clamped "
            "Subnormal FloatOperation ROUND_CEILING ROUND_FLOOR ROUND_DOWN ROUND_UP "
            "ROUND_HALF_DOWN ROUND_HALF_EVEN ROUND_HALF_UP ROUND_05UP"
        ),
        "random": (
            "Random seed random uniform randint randrange choice choices sample shuffle "
            "getrandbits randbytes triangular gauss expovariate normalvariate"
        ),
        "hashlib": (
            "md5 sha1 sha224 sha256 sha384 sha512 sha3_224 sha3_256 sha3_384 sha3_512 shake_128 "
            "shake_256 blake2b blake2s"
        ),
        "uuid": "UUID uuid3 uuid4 uuid5 NAMESPACE_DNS NAMESPACE_URL NAMESPACE_OID NAMESPACE_X500",
        "urllib.parse": (
            "urlparse urlunparse urlsplit urlunsplit urljoin urldefrag quote quote_plus "
            "quote_from_bytes unquote unquote_plus unquote_to_bytes urlencode parse_qs parse_qsl"
        ),
    }
)

ALLOWED_MODULES = frozenset(("world", *MODULE_MEMBERS))
MODULE_LIST = "、".join(("world", *MODULE_MEMBERS))
# 工具说明计入每轮请求，常用纯计算库的完整成员表按需在报错中列出。
IMPORT_GUIDE = (
    f"仅可导入 {MODULE_LIST}。均为受限成员，from 导入报错会列出可用成员。"
    "可写 import urllib.parse as url。以下模块仅提供列出的成员：\n"
    + "\n".join(
        f"{name}: {MODULE_MEMBERS[name]}"
        for name in ("asyncio", "urllib.parse", "hashlib", "uuid", "string", "csv", "tomllib")
    )
)
