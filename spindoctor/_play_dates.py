"""Read the play dates in RocketLauncher's statistics.

RocketLauncher writes ``Friday June 12, 2026 08:18:02 PM``: always in that
order, but with the weekday, month and AM/PM sign in the language Windows is
set to (``Freitag Juni 12, 2026 08:18:02``).  Older and hand-written files hold
``2026-06-12 20:18:02``.

A date that could be read two ways, such as ``05/06/2026``, isn't read at all:
a wrong date would put a game in the wrong place without a word.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta
from typing import Optional

# January to December per Windows language: the month's name, and after a "/"
# the form some languages use beside a day number.
_MONTHS = (
    # English, German, Dutch, Danish, Norwegian, Swedish
    "january february march april may june july august september october november december",
    "januar februar märz april mai juni juli august september oktober november dezember",
    "jänner feber märz april mai juni juli august september oktober november dezember",
    "januari februari maart april mei juni juli augustus september oktober november december",
    "januar februar marts april maj juni juli august september oktober november december",
    "januar februar mars april mai juni juli august september oktober november desember",
    "januari februari mars april maj juni juli augusti september oktober november december",
    # French, Spanish, Catalan, Italian, Portuguese, Romanian
    "janvier février mars avril mai juin juillet août septembre octobre novembre décembre",
    "enero febrero marzo abril mayo junio julio agosto septiembre/setiembre octubre "
    "noviembre diciembre",
    "gener febrer març abril maig juny juliol agost setembre octubre novembre desembre",
    "gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre "
    "dicembre",
    "janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro",
    "ianuarie februarie martie aprilie mai iunie iulie august septembrie octombrie noiembrie "
    "decembrie",
    # Finnish, Hungarian, Turkish
    "tammikuu/tammikuuta helmikuu/helmikuuta maaliskuu/maaliskuuta huhtikuu/huhtikuuta "
    "toukokuu/toukokuuta kesäkuu/kesäkuuta heinäkuu/heinäkuuta elokuu/elokuuta "
    "syyskuu/syyskuuta lokakuu/lokakuuta marraskuu/marraskuuta joulukuu/joulukuuta",
    "január február március április május június július augusztus szeptember október november "
    "december",
    "ocak şubat mart nisan mayıs haziran temmuz ağustos eylül ekim kasım aralık",
    # Polish, Czech, Slovak, Slovenian, Croatian
    "styczeń/stycznia luty/lutego marzec/marca kwiecień/kwietnia maj/maja czerwiec/czerwca "
    "lipiec/lipca sierpień/sierpnia wrzesień/września październik/października "
    "listopad/listopada grudzień/grudnia",
    "leden/ledna únor/února březen/března duben/dubna květen/května červen/června "
    "červenec/července srpen/srpna září říjen/října listopad/listopadu prosinec/prosince",
    "január/januára február/februára marec/marca apríl/apríla máj/mája jún/júna júl/júla "
    "august/augusta september/septembra október/októbra november/novembra december/decembra",
    "januar/januarja februar/februarja marec/marca april/aprila maj/maja junij/junija "
    "julij/julija avgust/avgusta september/septembra oktober/oktobra november/novembra "
    "december/decembra",
    "siječanj/siječnja veljača/veljače ožujak/ožujka travanj/travnja svibanj/svibnja "
    "lipanj/lipnja srpanj/srpnja kolovoz/kolovoza rujan/rujna listopad/listopada "
    "studeni/studenoga prosinac/prosinca",
    # Greek, Russian, Ukrainian, Bulgarian
    "ιανουάριος/ιανουαρίου φεβρουάριος/φεβρουαρίου μάρτιος/μαρτίου απρίλιος/απριλίου "
    "μάιος/μαΐου ιούνιος/ιουνίου ιούλιος/ιουλίου αύγουστος/αυγούστου "
    "σεπτέμβριος/σεπτεμβρίου οκτώβριος/οκτωβρίου νοέμβριος/νοεμβρίου δεκέμβριος/δεκεμβρίου",
    "январь/января февраль/февраля март/марта апрель/апреля май/мая июнь/июня июль/июля "
    "август/августа сентябрь/сентября октябрь/октября ноябрь/ноября декабрь/декабря",
    "січень/січня лютий/лютого березень/березня квітень/квітня травень/травня "
    "червень/червня липень/липня серпень/серпня вересень/вересня жовтень/жовтня "
    "листопад/листопада грудень/грудня",
    "януари февруари март април май юни юли август септември октомври ноември декември",
    # Chinese; Japanese and Korean number their months
    "一月 二月 三月 四月 五月 六月 七月 八月 九月 十月 十一月 十二月",
)
# "listopad" is November in Polish and Czech but October in Croatian, which the
# weekday tells apart.
_CROATIAN_DAYS = "ponedjeljak utorak srijeda četvrtak petak subota nedjelja"

_AM = "am vorm fm de öö πμ 午前 上午 오전"
_PM = "pm nachm em du ös μμ 午後 下午 오후"

# RocketLauncher may save in the PC's own code page, and the statistics are read
# as Western European: these are the others the languages above use.
_CODE_PAGES = ("cp1250", "cp1251", "cp1253", "cp1254")

_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?(\D*)$")
_NUMERIC_RE = re.compile(r"(\d{1,4})([-/.])(\d{1,2})\2(\d{1,4})")


def _plain(text: str) -> str:
    """Lower case without accents, so a month matches however it was saved."""
    bare = "".join(c for c in unicodedata.normalize("NFKD", text.casefold())
                   if not unicodedata.combining(c))
    return unicodedata.normalize("NFC", bare)


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W\d_]+", _plain(text))


_MONTH_NUMBERS: dict[str, set[int]] = {}
for _language in _MONTHS:
    for _number, _forms in enumerate(_language.split(), 1):
        for _form in _forms.split("/"):
            _MONTH_NUMBERS.setdefault(_plain(_form), set()).add(_number)
_CROATIAN = frozenset(_words(_CROATIAN_DAYS))
_AM_SIGNS, _PM_SIGNS = frozenset(_words(_AM)), frozenset(_words(_PM))


def _readings(text: str) -> list[str]:
    """*text*, then *text* as each other code page's bytes, for one saved in it."""
    out = [text]
    try:
        raw = text.encode("cp1252")
    except UnicodeEncodeError:
        return out
    for page in _CODE_PAGES:
        try:
            out.append(raw.decode(page))
        except UnicodeDecodeError:
            continue
    return out


def _month_named(text: str) -> Optional[int]:
    """The one month *text* names, or None."""
    for reading in _readings(text):
        words = _words(reading)
        found: set[int] = set()
        for word in words:
            months = _MONTH_NUMBERS.get(word, set())
            if len(months) > 1:
                months = {10} if _CROATIAN & set(words) else {11}
            found |= months
        if len(found) == 1:
            return found.pop()
    return None


def _hour(hour: int, sign: str) -> int:
    """*hour* on a 24-hour clock.  Many Windows languages have no AM/PM sign, so
    RocketLauncher's 12-hour time comes without one: the hour then stays as it
    is written, so the day is right and the time at most 12 hours off."""
    for reading in _readings(sign):
        words = _words(reading)
        signs = set(words) | {"".join(words)}  # "p. m."
        if signs & _PM_SIGNS:
            return hour + 12 if hour < 12 else hour
        if signs & _AM_SIGNS:
            return 0 if hour == 12 else hour
    return hour


def _numeric_date(text: str) -> Optional[tuple[int, int, int]]:
    """(year, month, day) of a date in numbers, when it can be read one way only."""
    match = _NUMERIC_RE.fullmatch(text)
    if match is None:
        return None
    first, mark, second, third = match.groups()
    a, b, c = int(first), int(second), int(third)
    if len(first) == 4:
        return a, b, c
    if len(third) != 4:
        return None
    # Dots are only used day first; slashes and dashes both ways.
    if mark == "." or a > 12 or a == b:
        return c, b, a
    return (c, a, b) if b > 12 else None


def possible_play_dates(value: str) -> list[datetime]:
    """Each time *value* can mean: two, 12 hours apart, when its 12-hour time
    has no AM/PM sign; none when it can't be read."""
    when = parse_play_date(value)
    if when is None:
        return []
    hour, _minute, _second, sign = _TIME_RE.search(value).groups()
    if _hour(12, sign) == 0 or _hour(1, sign) == 13 or not 1 <= int(hour) <= 12:
        return [when]
    return [when, when + timedelta(hours=-12 if int(hour) == 12 else 12)]


def parse_play_date(value: str) -> Optional[datetime]:
    """The date in *value*, or None when it can't be read for certain."""
    time = _TIME_RE.search(value)
    if time is None:
        return None
    date_text = value[:time.start()].strip()
    date = _numeric_date(date_text)
    if date is None:
        # Japanese and Korean months: "6月 12, 2026".
        numbered = re.search(r"(\d{1,2})\s*[月월]", date_text)
        month = int(numbered.group(1)) if numbered else _month_named(date_text)
        rest = date_text.replace(numbered.group(0), " ", 1) if numbered else date_text
        numbers = re.findall(r"\d+", rest)
        years = [n for n in numbers if len(n) == 4]
        days = [n for n in numbers if len(n) <= 2]
        if month is None or len(numbers) != 2 or len(years) != 1 or len(days) != 1:
            return None
        date = int(years[0]), month, int(days[0])
    hour, minute, second, sign = time.groups()
    try:
        return datetime(*date, _hour(int(hour), sign), int(minute), int(second or 0))
    except ValueError:
        return None
