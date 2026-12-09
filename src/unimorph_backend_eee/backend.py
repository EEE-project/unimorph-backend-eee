import csv
import importlib.resources
import logging

from unimorph_backend_eee._exceptions import (
    FeatureNotSupportedError,
    PosNotSupportedError,
    UnsupportedLanguageError,
)
from unimorph_backend_eee.profiles import _build_tags, _fallback_lookups
from unimorph_backend_eee.reverse import tag_to_ud
from unimorph_backend_eee.tags import (
    ASPECT_MAP,
    CASE_MAP,
    DEGREE_MAP,
    GENDER_MAP,
    LANGUAGE_CODE_MAP,
    NUMBER_MAP,
    PERSON_MAP,
    TENSE_ASPECT_MAP,
)

logger = logging.getLogger(__name__)

_POS_TOKEN = {"verb": "V", "noun": "N", "adjective": "ADJ"}
_TAG_POS = {v: k for k, v in _POS_TOKEN.items()}

_POS_TSV = {"noun": "noun-tags.tsv", "adjective": "adj-tags.tsv"}

_INDEX_CACHE: dict[str, dict[tuple[str, str], set[str]]] = {}
_REVERSE_INDEX_CACHE: dict[str, dict[str, set[tuple[str, str]]]] = {}
_TAGS_CACHE: dict[str, list[dict[str, str]]] = {}
_SLOT_CACHE: dict[str, list] = {}

# Supported POS per unimorph dataset code.
_SUPPORTED_POS: dict[str, list[str]] = {
    "ell": ["verb", "noun", "adjective"],
    "grc": ["noun", "adjective"],  # no verb data in grc.tsv
    "lat": ["noun", "adjective"],  # lat.tsv filtered to N+ADJ; verb tags have different structure
    "rus": ["noun", "adjective"],  # rus.tsv filtered to N+ADJ; verb past is gender-based, not person-based
    "spa": ["noun", "adjective"],  # spa.tsv filtered to N+ADJ; Spanish has no noun/adj case
    "tur": ["noun"],               # tur.tsv filtered to N; adj entries are LGSPEC1 predicative forms
}


def _load_index(language: str) -> dict[tuple[str, str], set[str]]:
    if language in _INDEX_CACHE:
        return _INDEX_CACHE[language]
    tsv = (
        importlib.resources.files("unimorph_backend_eee.data")
        .joinpath(f"{language}.tsv")
    )
    index: dict[tuple[str, str], set[str]] = {}
    try:
        text = tsv.read_text(encoding="utf-8")
    except Exception:
        logger.warning("UniMorph TSV not found for language '%s'", language)
        _INDEX_CACHE[language] = index
        return index
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        lemma_tsv, form, tag_tsv = parts
        if lemma_tsv.startswith("'"):  # elided/corrupt entry; real spelling also in TSV
            continue
        # Split comma-separated variants, strip particle prefixes, filter sentinels.
        # "θα δροσίζουμε, δροσίζομε" → {"δροσίζουμε", "δροσίζομε"}; "—" → nothing.
        for raw_variant in form.split(","):
            token = raw_variant.strip()
            if " " in token:
                token = token.rsplit(" ", 1)[1]
            if token and token != "—":
                index.setdefault((lemma_tsv, tag_tsv), set()).add(token)
    _INDEX_CACHE[language] = index
    return index


def _lookup(lemma: str, tag: str, language: str) -> set[str]:
    return _load_index(language).get((lemma, tag), set())


def _load_reverse_index(language: str) -> dict[str, set[tuple[str, str]]]:
    """Invert _load_index(language): surface form -> {(lemma, tag), ...}.

    Built from the same already-cleaned (lemma, tag) -> forms index inflect()
    reads (particle-stripped, comma-variant-split, sentinel-filtered) --
    reuses that cleaning rather than re-parsing the raw TSV.
    """
    if language in _REVERSE_INDEX_CACHE:
        return _REVERSE_INDEX_CACHE[language]
    reverse: dict[str, set[tuple[str, str]]] = {}
    for (lemma, tag), forms in _load_index(language).items():
        for form in forms:
            reverse.setdefault(form, set()).add((lemma, tag))
    _REVERSE_INDEX_CACHE[language] = reverse
    return reverse



def _aspect_token(aspect_ud: "str | None") -> "str | None":
    """UD Aspect -> UniMorph aspect token, or None if *aspect_ud* is None
    (callers decide what "no aspect specified" means for their own mood).
    Raises FeatureNotSupportedError for any other unrecognized value."""
    if aspect_ud is None:
        return None
    if aspect_ud not in ASPECT_MAP:
        raise FeatureNotSupportedError("Aspect", str(aspect_ud))
    return ASPECT_MAP[aspect_ud]


def ud_to_unimorph_tag(features: dict, pos: str) -> list[str]:
    """Translate a UD feature dict + POS to UniMorph tag(s)."""
    pos_token = _POS_TOKEN.get(pos)
    if pos_token is None:
        raise PosNotSupportedError(pos)

    remaining = dict(features)

    if pos == "verb":
        verbform = remaining.pop("VerbForm", None)
        if verbform in ("Part", "Inf"):
            raise FeatureNotSupportedError("VerbForm", verbform)

        remaining.pop("Voice", None)  # voice not present in UniMorph ell.tsv verb tags

        mood_ud = remaining.pop("Mood", None)

        person_ud = remaining.pop("Person", None)
        if person_ud not in PERSON_MAP:
            raise FeatureNotSupportedError("Person", str(person_ud))
        person = PERSON_MAP[person_ud]

        number_ud = remaining.pop("Number", None)
        if number_ud not in NUMBER_MAP:
            raise FeatureNotSupportedError("Number", str(number_ud))
        number = NUMBER_MAP[number_ud]

        if mood_ud == "Imp":
            remaining.pop("Tense", None)  # unimorph imperative tag carries no tense
            aspect_ud = remaining.pop("Aspect", None)
            if remaining:
                key, val = next(iter(remaining.items()))
                raise FeatureNotSupportedError(key, str(val))
            aspect_tok = _aspect_token(aspect_ud)
            if aspect_tok is None:
                return [f"V;{person};{number};IMP"]
            return [f"V;{person};{number};{aspect_tok};IMP"]

        tense_ud = remaining.pop("Tense", None)
        aspect_ud = remaining.pop("Aspect", None)

        if remaining:
            key, val = next(iter(remaining.items()))
            raise FeatureNotSupportedError(key, str(val))

        if mood_ud == "Sub":
            if aspect_ud is None:
                return [f"V;{person};{number};IPFV;SBJV", f"V;{person};{number};PFV;SBJV"]
            aspect_tok = _aspect_token(aspect_ud)
            return [f"V;{person};{number};{aspect_tok};SBJV"]

        ta_key = (tense_ud, aspect_ud)
        if ta_key not in TENSE_ASPECT_MAP:
            raise FeatureNotSupportedError("Tense+Aspect", f"{tense_ud}+{aspect_ud}")
        ta_result = TENSE_ASPECT_MAP[ta_key]

        if isinstance(ta_result, list):
            return [f"V;{person};{number};{asp};{tns}" for asp, tns in ta_result]
        asp, tns = ta_result
        return [f"V;{person};{number};{asp};{tns}"]

    else:  # noun / adjective
        degree_ud = remaining.pop("Degree", None)
        if degree_ud is not None and degree_ud not in DEGREE_MAP:
            raise FeatureNotSupportedError("Degree", str(degree_ud))
        degree = DEGREE_MAP.get(degree_ud) if degree_ud is not None else None

        case_ud = remaining.pop("Case", None)
        if case_ud not in CASE_MAP:
            raise FeatureNotSupportedError("Case", str(case_ud))
        case = CASE_MAP[case_ud]

        number_ud = remaining.pop("Number", None)
        if number_ud not in NUMBER_MAP:
            raise FeatureNotSupportedError("Number", str(number_ud))
        number = NUMBER_MAP[number_ud]

        gender_ud = remaining.pop("Gender", None)
        gender = GENDER_MAP.get(gender_ud)
        if gender_ud is not None and gender is None:
            raise FeatureNotSupportedError("Gender", str(gender_ud))

        if remaining:
            key, val = next(iter(remaining.items()))
            raise FeatureNotSupportedError(key, str(val))

        parts = [pos_token, case, number]
        if gender:
            parts.append(gender)
        if degree:
            parts.append(degree)
        return [";".join(parts)]


class UniMorphBackend:
    def __init__(self, language: str = "") -> None:
        self._language = language

    def inflect(self, lemma: str, features: dict | str, pos: str, **_kw) -> set[str]:
        language = _kw.get("language") or self._language
        if not language or language not in LANGUAGE_CODE_MAP:
            raise UnsupportedLanguageError(language or "<no language>")

        unimorph_code = LANGUAGE_CODE_MAP[language]

        if isinstance(features, str):
            # Direct tag lookup: skip POS gating and _build_tags. Callers using str
            # features are responsible for providing a valid UniMorph tag. Languages
            # with no data for a given POS (e.g. grc verbs) silently return set().
            result = _lookup(lemma, features, unimorph_code)
            return {f for f in result if f and f not in {"UNK", "—"}}

        # grc/verb is not supported by UniMorph
        if unimorph_code == "grc" and pos == "verb":
            logger.warning(
                "UniMorphBackend called for grc/verb — UniMorph does not "
                "support Ancient Greek verbs; use AncientGreekBackend instead"
            )
            raise PosNotSupportedError(pos)

        allowed_pos = _SUPPORTED_POS.get(unimorph_code, [])
        if allowed_pos and pos not in allowed_pos:
            raise PosNotSupportedError(pos)

        tags = _build_tags(unimorph_code, pos, features)

        results: set[str] = set()
        for tag in tags:
            results |= _lookup(lemma, tag, unimorph_code)

        results |= _fallback_lookups(unimorph_code, pos, lemma, tags, features, _lookup)

        return {f for f in results if f and f not in {"UNK", "—"}}

    def list_lemmas(self, pos: str, language: str | None = None) -> list[str]:
        language = language or self._language
        if not language or language not in LANGUAGE_CODE_MAP:
            return []
        pos_token = _POS_TOKEN.get(pos)
        if pos_token is None:
            return []
        unimorph_code = LANGUAGE_CODE_MAP[language]
        index = _load_index(unimorph_code)
        prefix = pos_token + ";"
        lemmas = {lemma for (lemma, tag) in index if tag.startswith(prefix)}
        # ell.tsv contains conjugated forms as spurious lemmas (Wiktionary scraping artifact).
        # Modern Greek verbal lemmas always end in ω/ώ (active) or μαι (deponent/passive).
        if unimorph_code == "ell" and pos == "verb":
            lemmas = {l for l in lemmas if l.endswith(("ω", "ώ", "μαι"))}
        return sorted(lemmas)

    def analyze(self, form: str, language: str | None = None) -> list[dict]:
        """Reverse lookup: candidate (lemma, pos, UD features) analyses for a surface form.

        Inverts the same (lemma, tag) -> forms index inflect() reads (see
        _load_reverse_index), then converts each raw UniMorph tag to UD FEATS
        via tag_to_ud() -- a general tag-string parser that covers verb too,
        unlike get_tags()'s TSV table (no verb-tags.tsv exists). pos is
        derived from the tag's own leading token (N/ADJ/V); a tag with an
        unrecognized leading token is skipped, matching tag_to_ud()'s own
        "unrecognised POS -> {}" convention.

        ``language`` names the dataset. Without it, the language the instance
        was built with is used. Returns [] if neither is set or the form matches nothing.
        """
        language = language or self._language
        if not language or language not in LANGUAGE_CODE_MAP:
            return []
        unimorph_code = LANGUAGE_CODE_MAP[language]
        results = []
        for lemma, tag in _load_reverse_index(unimorph_code).get(form, ()):
            pos = _TAG_POS.get(tag.split(";", 1)[0])
            if pos is None:
                continue
            results.append({
                "lemma": lemma,
                "pos": pos,
                "tag": tag,
                "features": tag_to_ud(tag),
            })
        return results

    def get_tags(self, pos: str) -> list[dict[str, str]]:
        if pos in _TAGS_CACHE:
            return _TAGS_CACHE[pos]
        filename = _POS_TSV.get(pos)
        if filename is None:
            return []
        data_pkg = importlib.resources.files("unimorph_backend_eee.data")
        text = (data_pkg / filename).read_text(encoding="utf-8")
        reader = csv.DictReader(text.splitlines(), delimiter="\t")
        result = [{k: v for k, v in row.items() if v} for row in reader]
        _TAGS_CACHE[pos] = result
        return result

    def get_slot_templates(
        self, lang: str, pos: str, terms_lang: str = "en"
    ) -> list | None:
        """Return slot templates for pos, derived from the bundled TSV tag table.

        lang and terms_lang are accepted for API compatibility but ignored —
        the TSV is language-independent and labels are the tag strings themselves.
        Results are cached per pos (module-level, matching _TAGS_CACHE's own
        convention) -- get_tags(pos) was already cached, but the SlotTemplate
        list built from it was rebuilt from scratch on every call.
        """
        if pos in _SLOT_CACHE:
            return _SLOT_CACHE[pos]
        from eee_project._slot_template import SlotTemplate
        tags = self.get_tags(pos)
        if not tags:
            return None
        result = [
            SlotTemplate(label=r["tag"], tag_type="ud", tag=r["tag"],
                         features={k: v for k, v in r.items() if k != "tag"})
            for r in tags
        ]
        _SLOT_CACHE[pos] = result
        return result

    def supported_languages(self) -> list[str]:
        return list(_SUPPORTED_POS.keys())
