"""Arcade versions of each series, told apart by the date code in the game's own files."""
from bisect import bisect_right


# The day each version came out in Japan, oldest first. A game belongs to the last one released by
# its date code. An original that shares its series' name isn't listed, and neither are versions
# older than spice2x can run.
VERSIONS: dict[str, tuple[tuple[int, str], ...]] = {
    "beatmania IIDX": (
        (20100915, "18 Resort Anthem"),
        (20110915, "19 Lincle"),
        (20120919, "20 tricoro"),
        (20131113, "21 SPADA"),
        (20140917, "22 PENDUAL"),
        (20151111, "23 copula"),
        (20161026, "24 SINOBUZ"),
        (20171221, "25 CANNON BALLERS"),
        (20181107, "26 Rootage"),
        (20191016, "27 HEROIC VERSE"),
        (20201028, "28 BISTROVER"),
        (20211013, "29 CastHour"),
        (20221019, "30 RESIDENT"),
        (20231018, "31 EPOLIS"),
        (20241009, "32 Pinky Crush"),
        (20250917, "33 Sparkle Shower"),
        (20260916, "34 ZINRAI"),
    ),
    "SOUND VOLTEX": (
        (20120118, "BOOTH"),
        (20130605, "II -infinite infection-"),
        (20141120, "III GRAVITY WARS"),
        (20161221, "IV HEAVENLY HAVEN"),
        (20190228, "VIVID WAVE"),
        (20210217, "EXCEED GEAR"),
        (20251224, "∇"),
    ),
    "pop'n music": (
        (20101209, "19 TUNE STREET"),
        (20111207, "20 fantasia"),
        (20121205, "Sunny Park"),
        (20140625, "Lapistoria"),
        (20151126, "éclale"),
        (20161214, "Usagi to Neko to Shounen no Yume"),
        (20181017, "peace"),
        (20201209, "Kaimei Riddles"),
        (20220913, "UniLab"),
        (20240925, "Jam&Fizz"),
        (20251218, "High☆Cheers!!"),
    ),
    "jubeat": (
        (20090805, "ripples"),
        (20100729, "knit"),
        (20110915, "copious"),
        (20120925, "saucer"),
        (20140303, "saucer fulfill"),
        (20150220, "prop"),
        (20160330, "Qubell"),
        (20170726, "clan"),
        (20180905, "festo"),
        (20220803, "Ave."),
        (20230920, "beyond the Ave."),
        (20261215, "U'nit"),
    ),
    "DanceDanceRevolution": (
        (20100707, "X2"),
        (20111116, "X3 VS 2ndMIX"),
        (20130314, "(2013)"),
        (20140512, "(2014)"),
        (20160330, "A"),
        (20190320, "A20"),
        (20200701, "A20 PLUS"),
        (20220317, "A3"),
        (20240612, "WORLD"),
    ),
    "GITADORA": (
        (20140305, "OverDrive"),
        (20150421, "Tri-Boost"),
        (20161214, "Tri-Boost Re:EVOLVE"),
        (20170906, "Matixx"),
        (20180912, "EXCHAIN"),
        (20191002, "NEX+AGE"),
        (20210421, "HIGH-VOLTAGE"),
        (20221214, "FUZZ-UP"),
        (20240313, "GALAXY WAVE"),
        (20250317, "GALAXY WAVE DELTA"),
    ),
    "NOSTALGIA": (
        (20170719, "FORTE"),
        (20180926, "Op.2"),
        (20191202, "Op.3"),
    ),
    "REFLEC BEAT": (
        (20111116, "limelight"),
        (20121121, "colette"),
        (20140604, "groovin'!!"),
        (20141120, "groovin'!! Upper"),
        (20151028, "VOLZZA"),
        (20160324, "VOLZZA 2"),
        (20161201, "The Reflesia of Eternity"),
    ),
}

VERSION_NAMES = frozenset(f"{series} {name}" for series, versions in VERSIONS.items() for _, name in versions)


def version_name(series: str, date_code: str) -> str:
    """The series' name with its version, or on its own if the version isn't known."""
    versions = VERSIONS.get(series, ())
    if not versions or not date_code:
        return series
    index = bisect_right([date for date, _ in versions], int(date_code[:8]))
    return f"{series} {versions[index - 1][1]}" if index else series


def is_automatic_name(name: str) -> bool:
    """Whether a library name is one the launcher gives, so a better one can replace it."""
    return name in VERSIONS or name in VERSION_NAMES
