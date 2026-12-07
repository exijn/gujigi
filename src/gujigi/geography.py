"""Conservative region labels from a posting's work-location text."""

import re

REGIONS = ("SEOUL", "GYEONGGI_INCHEON", "GWANGJU_JEONNAM", "OTHER_KOREA", "DOMESTIC_REMOTE")

SEOUL = re.compile(r"서울|seoul|강남|서초|구로|가산디지털|마곡|성수|여의도", re.IGNORECASE)
GYEONGGI = re.compile(
    r"경기|인천|gyeonggi|incheon|판교|pangyo|성남|seongnam|분당|bundang|"
    r"수원|suwon|용인|yongin|안양|anyang|과천|gwacheon|광교|gwanggyo|"
    r"경기\s*광주|광주시|gwangju-si",
    re.IGNORECASE,
)
GWANGJU_JEONNAM = re.compile(
    r"광주광역시|전남광주|광주\s*(?:동구|서구|남구|북구|광산구|첨단지구|AI\s*집적단지)|"
    r"gwangju\s*(?:metropolitan|buk-gu|gwangsan-gu)|"
    r"전남|전라남도|jeollanam|나주|naju",
    re.IGNORECASE,
)
OTHER = re.compile(
    r"부산|대구|대전|세종|울산|충북|충남|충청|전북|전라북도|강원|제주|"
    r"경북|경남|경상|busan|daegu|daejeon|sejong|ulsan|chungcheong|"
    r"jeollabuk|gangwon|jeju|gyeongsang",
    re.IGNORECASE,
)
KOREA = re.compile(r"대한민국|남한|한국|south korea|republic of korea|\bKR\b", re.IGNORECASE)
REMOTE = re.compile(r"재택|원격|remote|work from home", re.IGNORECASE)
OVERSEAS_ONLY = re.compile(r"north korea|북한|해외\s*근무|overseas only", re.IGNORECASE)


def regions_for_location(location: str | None) -> tuple[str, ...]:
    """Return each supported region once; bare 'Gwangju' stays ambiguous."""
    if not location:
        return ()
    regions = []
    for region, pattern in (
        ("SEOUL", SEOUL),
        ("GYEONGGI_INCHEON", GYEONGGI),
        ("GWANGJU_JEONNAM", GWANGJU_JEONNAM),
        ("OTHER_KOREA", OTHER),
    ):
        if pattern.search(location):
            regions.append(region)
    if REMOTE.search(location) and KOREA.search(location):
        regions.append("DOMESTIC_REMOTE")
    if OVERSEAS_ONLY.search(location) and not regions:
        return ()
    return tuple(regions)


def is_domestic_location(location: str | None) -> bool:
    if regions_for_location(location):
        return True
    # Greenhouse/Lever sometimes identify only Gwangju. It is a domestic
    # discovery hint, but no region is assigned without a province or district.
    return bool(
        location
        and (
            KOREA.search(location)
            or re.fullmatch(r"\s*(?:광주|Gwangju)\s*", location, re.IGNORECASE)
        )
        and not OVERSEAS_ONLY.search(location)
    )


def metric_region(location: str | None) -> str:
    regions = regions_for_location(location)
    if len(regions) == 1:
        return regions[0]
    return "MULTI_REGION" if regions else "UNKNOWN"


def posting_language(title: str, evidence: list[str]) -> str:
    text = " ".join((title, *evidence))[:4000]
    if re.search(r"[가-힣]{2,}", text):
        return "KOREAN"
    if re.search(r"[A-Za-z]{3,}", text):
        return "ENGLISH"
    return "UNKNOWN"
