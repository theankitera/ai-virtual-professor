"""AI Virtual Professor voice: MadhurNeural (Indian male) via edge-tts.

PrabhatNeural wala purana Node implementation Microsoft ke naye
Sec-MS-GEC v2 check par fail hokar Google fallback par ja raha tha.
Ye Python function maintained edge-tts library use karta hai; agar
Edge kabhi fail ho to Google TTS fallback lesson ko rokta nahi.
Response header X-TTS-Provider batata hai asli awaaz kahan se aayi.
"""

import asyncio
import html
import json
import re
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler

ALLOWED_VOICES = {
    "MadhurNeural": "hi-IN-MadhurNeural",
    "PrabhatNeural": "en-IN-PrabhatNeural",
    "NeerjaNeural": "en-IN-NeerjaNeural",
}
MAX_TEXT_CHARS = 700
CACHE_MAX = 80
RATE_LIMIT_WINDOW = 60
RATE_LIMIT_MAX = 40
_audio_cache = {}
_rate_buckets = {}


_GENERIC_PRIMITIVES = {
    "int", "char", "float", "double", "long", "short", "bool",
    "boolean", "byte", "void", "string", "unsigned", "size_t",
}


def _generic_repl(match):
    # Generics ke andar wala hissa asal type hi ho tabhi badlo:
    # har comma-hissa Capitalized type, primitive, ek-akshar type
    # parameter (T/K/V) ya nested badlav ka "X of Y" roop ho.
    # Warna aam tulna (Foo<bar>) vaise ki vaisi chhod do.
    inner = match.group(2).strip()
    for part in inner.split(","):
        part = part.strip().rstrip("*&").removesuffix("[]").strip()
        if part.startswith("?"):
            part = part[1:].strip()
        if not part:
            return match.group(0)
        for token in part.split():
            token = token.rstrip("*&").removesuffix("[]")
            if token in ("of", "extends", "super", "const"):
                continue
            if token[0].isupper() or token in _GENERIC_PRIMITIVES:
                continue
            return match.group(0)
    return match.group(1) + " of " + inner


def _ordinal_word(number):
    # 32nd/101st/1001st jaise bade ordinal poore shabdon mein:
    # sirf 1st-31st/40th/50th/100th ki list thi, baaki akshar-akshar
    # bante the. 9999 tak; usse bada ank vaise ka vaisa chhod do.
    ones = ("", "first", "second", "third", "fourth", "fifth",
            "sixth", "seventh", "eighth", "ninth", "tenth",
            "eleventh", "twelfth", "thirteenth", "fourteenth",
            "fifteenth", "sixteenth", "seventeenth", "eighteenth",
            "nineteenth")
    tens = ("", "", "twenty", "thirty", "forty", "fifty", "sixty",
            "seventy", "eighty", "ninety")
    tens_ord = ("", "", "twentieth", "thirtieth", "fortieth",
                "fiftieth", "sixtieth", "seventieth", "eightieth",
                "ninetieth")
    cardinal = ("", "one", "two", "three", "four", "five", "six",
                "seven", "eight", "nine")
    if not 1 <= number <= 9999:
        return None
    parts = []
    thousands, rest = divmod(number, 1000)
    hundreds, rest = divmod(rest, 100)
    if thousands:
        parts.append(cardinal[thousands] if rest or hundreds
                     else cardinal[thousands] + " thousandth")
        if rest or hundreds:
            parts[-1] += " thousand"
    if hundreds:
        parts.append(cardinal[hundreds] + " hundred" if rest
                     else cardinal[hundreds] + " hundredth")
    if rest:
        if rest < 20:
            parts.append(ones[rest])
        elif rest % 10:
            parts.append(tens[rest // 10] + " " + ones[rest % 10])
        else:
            parts.append(tens_ord[rest // 10])
    # Ek-akshar wala hundred/thousand ("one hundredth") ki jagah
    # purana roop rakho jab aage kuch na ho: 100th = hundredth.
    if number == 100:
        return "hundredth"
    if number == 1000:
        return "thousandth"
    return " ".join(parts)


def _clean_for_speech(text):
    # Board par dikhne wale markdown chinh professor bol na de:
    # **bold**, # heading, `code`, [link](url) aur chinhon ko
    # bolne layak shabdon mein badlo. Asli shabd nahi badalte.
    # Markup safai sabse pehle: HTML entity (&amp; "and amp;",
    # &lt; "address of lt;" banta tha), tasveer ![alt](url) ka
    # "!" "not" banta tha, markdown table ki har pipe "ya" aur
    # separator "---" bolta tha, aur <b>bold</b> jaise tag
    # "chhota hai b bada hai" bante the. Entity sirf semicolon
    # wali pakdo (AT&T, Ram & Shyam nahi phanste), tag sirf
    # jaane-maane naam wale (List<String>, a < b nahi phanste),
    # table sirf woh line jo pipe se shuru/khatm ho aur jisme
    # kam se kam do pipe hon (a | b, P(A|B), ||v|| nahi phanste).
    # Python f-string vaise ka vaisa bachta tha: f'Hello
    # {name}' mein quote/brace awaaz mein rukawat bante the
    # aur {x:.2f} ka format hissa "x:0.2f" ban jata tha.
    # Sirf chipka f'...'/f"..." roop pakdo, andar ke {expr}
    # ko expr bolo; aam uddharan 'hello' aur shabd of nahi
    # phanste. :format wala hissa pehle chhod diya jata tha,
    # isliye {total:.2f} mein "2 decimal tak" wali asal
    # seekh gayab ho jati thi aur {arr[1:3]} slice ka colon
    # format samajh kar "arr 1" ban jata tha. Ab sirf asal
    # format-spec (align/sign/chaudai/precision/type) ko
    # shabdon mein bolo; slice jaisa colon expr mein hi
    # rahe. !r/!s/!a conversion bhi shabdon mein.
    def _fstring_expr_repl(match):
        expr = match.group(1).strip()
        conv = match.group(2)
        spec = match.group(3)
        parts = []
        if conv:
            parts.append({"r": "repr roop", "s": "string roop",
                          "a": "ascii roop"}[conv])
        if spec and re.search(r"%[A-Za-z]", spec):
            # Taareekh wala spec {d:%Y-%m-%d}: chinh alag-alag
            # bolne se "percent Y percent m" banta tha.
            parts.append("taareekh ke roop mein")
        elif spec:
            parsed = re.fullmatch(
                r"(?:(.)?([<>=^]))?([+\- ])?(#)?(0)?(\d+)?"
                r"([,_])?(?:\.(\d+))?([bcdeEfFgGnosxX%])?",
                spec)
            if not parsed or not any(parsed.groups()):
                # Asal format-spec nahi (slice ka colon aadi):
                # poora hissa expr hi hai, colon samet rakho.
                return match.group(0)[1:-1]
            (fill, align, sign, alt, zero, width,
             grouping, precision, kind) = parsed.groups()
            if sign == "+":
                parts.append("plus chinh ke saath")
            if grouping == ",":
                parts.append("hazaar par comma")
            elif grouping == "_":
                parts.append("hazaar par underscore")
            if precision is not None and kind in (None, "f", "F"):
                parts.append(precision + " decimal tak")
            elif precision is not None and kind == "%":
                parts.append("percent roop, " + precision
                             + " decimal tak")
            elif kind == "%":
                parts.append("percent roop")
            elif kind in ("f", "F"):
                parts.append("decimal roop")
            elif kind in ("e", "E"):
                parts.append("scientific notation"
                             + (", " + precision + " decimal tak"
                                if precision is not None else ""))
            elif kind in ("g", "G"):
                parts.append("chhota roop")
            elif kind == "x":
                parts.append("hex roop"
                             + (", 0x ke saath" if alt else ""))
            elif kind == "X":
                parts.append("bade akshar hex roop"
                             + (", 0x ke saath" if alt else ""))
            elif kind == "o":
                parts.append("octal roop")
            elif kind == "b":
                parts.append("binary roop")
            elif kind in ("d", "n"):
                parts.append("poora ank")
            elif kind == "c":
                parts.append("akshar roop")
            elif kind == "s":
                parts.append("string roop")
            if width:
                if zero and not align:
                    parts.append(width
                                 + " ank tak, aage zero")
                elif align:
                    taraf = {"<": "baayein taraf",
                             ">": "daayein taraf",
                             "^": "beech mein",
                             "=": "chinh ke baad"}[align]
                    parts.append(width + " chaudi jagah, "
                                 + taraf)
                    fill_names = {"*": "star", "-": "dash",
                                  "_": "underscore",
                                  "0": "zero", ".": "dot",
                                  "#": "hash"}
                    if fill in fill_names:
                        parts.append(fill_names[fill]
                                     + " se bharkar")
                else:
                    parts.append(width + " chaudi jagah")
        if parts:
            if expr.endswith("="):
                # Debug roop {x=:.2f}: "x barabar , 2 decimal"
                # mein comma se pehle khaali jagah aati thi.
                expr = expr[:-1].strip() + " barabar"
            return expr + ", " + ", ".join(parts)
        return expr

    def _fstring_inner(inner):
        inner = inner.replace("{{", "\x00") \
                     .replace("}}", "\x01")
        inner = re.sub(
            r"\{([^{}!]+?)(?:!([rsa]))?(?::(?!=)([^{}]*))?\}",
            _fstring_expr_repl, inner)
        return inner.replace("\x00", "{") \
                    .replace("\x01", "}")

    def _fstring_repl(match):
        return "f-string " + _fstring_inner(
            match.group(2)).strip()
    # Quote ke andar wala escape chipak jata tha:
    # print('hello\nworld') "backslash nworld",
    # print('tab\there') "backslash there" (tab gayab,
    # shabd hi badal gaya), 'name\tage' "backslash tage",
    # 'It\'s fine' "It backslash s fine'" (aakhri quote
    # bachta tha) aur "She said \"hi\"" mein bhi quote
    # leak hota tha. Quote hatne ke baad ye pehchanna
    # mushkil hai ki \n escape hai ya path ka hissa
    # (docs\notes), isliye quote rehte hue hi andar ke
    # escape shabdon mein badlo. Raw string r'\n' asal
    # backslash-n hai, use mat chhedo; drive path
    # 'C:\Users\ankit' aur UNC '\\server\share' bhi
    # vaise hi. LaTeX '\alpha + \beta' mein \a/\b
    # escape nahi, command hai — jaane-maane command
    # naam vaise hi rehne do. \\ (double backslash) aur
    # \d/\w jaise regex class baad wale niyam sambhalte
    # hain, yahan mat badlo — 'a\\nb' mein dusra
    # backslash escape nahi hai, isliye peeche backslash
    # ho to escape mat pakdo.
    _latex_cmds = {
        "alpha", "beta", "gamma", "delta", "epsilon",
        "zeta", "eta", "theta", "iota", "kappa", "lambda",
        "mu", "nu", "xi", "pi", "rho", "sigma", "tau",
        "upsilon", "phi", "chi", "psi", "omega", "frac",
        "sqrt", "text", "textbf", "textit", "vec", "bar",
        "hat", "tilde", "sum", "prod", "int", "infty",
        "approx", "equiv", "times", "cdot", "forall",
        "exists", "partial", "nabla", "rightarrow",
        "leftarrow", "ldots", "cdots", "quad", "qquad",
        "begin", "end", "left", "right", "mathbf",
        "mathrm", "mathit", "binom", "displaystyle",
    }

    def _quoted_escape_words(match):
        quote, inner = match.group(1), match.group(2)
        if "\\" not in inner:
            return match.group(0)
        before = text[:match.start()]
        if re.search(r"(?<![A-Za-z])(?:r|rb|br|fr|rf)$",
                     before, flags=re.I):
            return match.group(0)
        # Drive akshar akela hota hai: 'Error:\n...' mein
        # r:\ drive nahi, shabd ke baad colon+escape hai.
        if re.search(r"(?<![A-Za-z])[A-Za-z]:\\", inner) \
                or inner.startswith("\\\\"):
            return match.group(0)

        def _escape_repl(esc):
            body = esc.group(1)
            if body == "'":
                return " backslash single quote "
            if body == '"':
                return " backslash quote "
            if body[0] in "ntrbfav0":
                word = body
                if word in _latex_cmds:
                    return esc.group(0)
                return (" backslash " + body[0] + " "
                        + body[1:])
            return esc.group(0)

        # \x41B mein B alag akshar hai, isliye hex ank ke
        # baad A-F akshar rok mat lagao; \x414 bhi \x41
        # ke baad 4 hi hai.
        inner = re.sub(r"(?<!\\)\\x([0-9A-Fa-f]{2})",
                       r" backslash x \1 ", inner)
        inner = re.sub(r"(?<!\\)\\u([0-9A-Fa-f]{4})",
                       r" backslash u \1 ", inner)
        inner = re.sub(r"(?<!\\)\\(['\"]|[ntrbfav0][a-z]*)",
                       _escape_repl, inner)
        # 'Error:\nSomething' mein colon ke baad ka space
        # baad wala niyam kha jata tha ("Error:backslash
        # n"); colon ke baad comma pause ke liye rakho.
        inner = re.sub(r":\s+(backslash )", r":, \1", inner)
        return quote + inner + quote
    # CSS rule vaise ka vaisa bachta tha: .btn:hover
    # { color: #D32F2F; } ".btn:hover dictionary color
    # colon hash D, 3, 2, F..." bolta tha (brace ko
    # dictionary, hex rang akshar-akshar, ::before ko
    # scope). Ab sirf pakka CSS roop pakdo: selector
    # ke baad { } aur andar jaane-maani CSS property
    # wali declaration (prop: value;) ho tabhi badlo.
    # JS function, Python dict/set, if-block mein aisi
    # property nahi hoti, isliye woh nahi phanste.
    # Selector mein .class, #id, :hover, ::before,
    # [type='text'], > + ~ aur descendant ko shabdon
    # mein bolo; value mein hex rang, var(), calc(),
    # rgb(), gradient, !important aur vh/fr jaise
    # unit saaf bolo. @media/@keyframes/@supports ka
    # bahari brace bhi shabdon mein.
    _css_props = {
        "color", "background", "background-color",
        "background-image", "background-size",
        "background-position", "background-repeat",
        "font", "font-family", "font-size", "font-weight",
        "font-style", "line-height", "letter-spacing",
        "text-align", "text-decoration", "text-transform",
        "text-shadow", "text-indent", "word-spacing",
        "white-space", "vertical-align", "direction",
        "margin", "margin-top", "margin-bottom",
        "margin-left", "margin-right", "padding",
        "padding-top", "padding-bottom", "padding-left",
        "padding-right", "border", "border-top",
        "border-bottom", "border-left", "border-right",
        "border-radius", "border-color", "border-width",
        "border-style", "outline", "box-shadow",
        "box-sizing", "width", "height", "min-width",
        "max-width", "min-height", "max-height", "display",
        "position", "top", "bottom", "left", "right",
        "z-index", "float", "clear", "overflow",
        "overflow-x", "overflow-y", "visibility",
        "opacity", "cursor", "content", "flex",
        "flex-direction", "flex-wrap", "flex-grow",
        "flex-shrink", "flex-basis", "justify-content",
        "align-items", "align-content", "align-self",
        "order", "gap", "row-gap", "column-gap", "grid",
        "grid-template-columns", "grid-template-rows",
        "grid-column", "grid-row", "grid-area",
        "grid-gap", "place-items", "list-style",
        "list-style-type", "object-fit", "object-position",
        "transform", "transform-origin", "transition",
        "transition-property", "transition-duration",
        "animation", "animation-name",
        "animation-duration", "filter", "backdrop-filter",
        "pointer-events", "user-select", "resize",
        "scroll-behavior", "aspect-ratio", "inset",
        "src", "unicode-range", "font-display",
        "border-collapse", "border-spacing",
        "table-layout", "caption-side", "empty-cells",
        "quotes", "counter-reset", "counter-increment",
        "page-break-before", "page-break-after",
        "word-break", "word-wrap", "overflow-wrap",
        "text-overflow", "line-clamp", "clip-path",
        "mask", "mix-blend-mode", "isolation",
        "will-change", "touch-action", "appearance",
        "accent-color", "caret-color", "fill", "stroke",
    }

    def _css_value(value):
        value = value.strip()
        if value in ("''", '""'):
            return "khaali"
        suffix = ""
        if value.endswith("!important"):
            value = value[:-10].strip()
            suffix = ", sabse important"
        # Hex rang: #D32F2F -> hex color d 3 2 f 2 f
        # (bada F akele "farad" ban jata tha).
        value = re.sub(
            r"#([0-9A-Fa-f]{3,8})\b",
            lambda m: "hex color " + " ".join(
                m.group(1).lower()), value)
        # var(--main-color) / var(--x, red)
        def _var_repl(m):
            name = m.group(1).replace("-", " ").strip()
            out = name + " variable"
            if m.group(2):
                out += ", na mile to " + _css_value(
                    m.group(2))
            return out
        value = re.sub(
            r"var\(\s*--([\w-]+)\s*(?:,([^)]*))?\)",
            _var_repl, value)
        # url('photo.jpg') -> url photo.jpg
        value = re.sub(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)",
                       r"url \1", value)
        # calc(100% - 20px): chinh shabdon mein.
        def _calc_repl(m):
            expr = m.group(1)
            expr = re.sub(r"\s*-\s*", " minus ", expr)
            expr = re.sub(r"\s*\+\s*", " plus ", expr)
            expr = re.sub(r"\s*\*\s*", " guna ", expr)
            expr = re.sub(r"\s*/\s*", " bhaag ", expr)
            return "calc, " + expr.strip()
        value = re.sub(r"calc\(([^()]*)\)", _calc_repl, value)
        # rgb()/rgba()/hsl()/hsla(): akshar alag-alag.
        value = re.sub(
            r"\b(rgba?|hsla?)\(([^()]*)\)",
            lambda m: " ".join(m.group(1)) + " "
            + m.group(2).replace("/", ", alpha "),
            value)
        # Baaki function: linear-gradient(to right, red),
        # rotate(0deg), translateX(-50%), repeat(3, 1fr).
        def _func_repl(m):
            name = m.group(1)
            name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
            name = name.replace("-", " ")
            args = m.group(2).strip()
            args = re.sub(r"(?<=\s)-(?=\d)", "minus ", args)
            if args.startswith("-"):
                args = "minus " + args[1:]
            return name + " " + args
        for _ in range(3):
            new = re.sub(r"\b([A-Za-z][\w-]*)\(([^()]*)\)",
                         _func_repl, value)
            if new == value:
                break
            value = new
        # Quote hatao, hyphen wala shabd alag karo
        # (sans-serif, border-box, space-between).
        value = value.replace("'", "").replace('"', "")
        value = re.sub(r"(?<=[A-Za-z])-(?=[A-Za-z])", " ",
                       value)
        # vh/vw/fr/ms unit akshar mein saaf sunai dein.
        value = re.sub(
            r"(\d)(vmin|vmax|vh|vw|fr|ms)\b",
            lambda m: m.group(1) + " " + " ".join(
                m.group(2)), value)
        value = re.sub(r"(?<=\s)-(?=\d)", "minus ", value)
        if value.startswith("-"):
            value = "minus " + value[1:]
        value = value.replace("%", " percent")
        value = value.replace("/", " slash ")
        return re.sub(r"\s+", " ", value).strip() + suffix

    _html_tags = {
        "html", "body", "head", "div", "span", "p", "a",
        "ul", "ol", "li", "table", "thead", "tbody", "tr",
        "td", "th", "form", "input", "button", "select",
        "option", "textarea", "label", "img", "video",
        "audio", "canvas", "svg", "nav", "header",
        "footer", "main", "section", "article", "aside",
        "h1", "h2", "h3", "h4", "h5", "h6", "strong", "em",
        "small", "code", "pre", "blockquote", "figure",
        "figcaption", "details", "summary", "dialog",
        "fieldset", "legend", "hr", "br", "i", "b", "u",
        "s", "sub", "sup", "mark", "time", "data",
    }

    def _css_compound(comp, allow_bare=False):
        # Ek compound selector: div.btn#main:hover aadi.
        # Pakka roop na ho to None (rule nahi badlega).
        if comp == "*":
            return "sab elements"
        if comp == ":root":
            return "root"
        if comp in ("from", "to"):
            return comp
        if re.fullmatch(r"\d+%", comp):
            return comp
        pieces = []
        rest = comp
        m = re.match(r"([a-zA-Z][\w-]*)", rest)
        if m:
            # Akela ajnabee shabd (CSS mein .btn wala
            # "mein") element nahi hai; jaana-maana tag,
            # class/id ke saath wala naam, ya poora
            # selector akela ho tabhi element maano.
            if m.group(1).lower() not in _html_tags \
                    and not allow_bare \
                    and m.end() == len(rest):
                return None
            pieces.append(m.group(1))
            rest = rest[m.end():]
        pseudo_par = {
            "hover": "hover par", "focus": "focus par",
            "active": "active hone par",
            "visited": "visited link par",
            "disabled": "disabled hone par",
            "enabled": "enabled hone par",
            "checked": "checked hone par",
            "first-child": "pehla child",
            "last-child": "aakhri child",
            "first-of-type": "apni type ka pehla",
            "last-of-type": "apni type ka aakhri",
            "only-child": "akela child",
            "empty": "khaali hone par",
            "required": "required hone par",
            "root": "root",
        }
        pseudo_elem = {
            "before": "ke pehle wala hissa",
            "after": "ke baad wala hissa",
            "placeholder": "placeholder",
            "first-line": "pehli line",
            "first-letter": "pehla akshar",
            "selection": "select kiya hua hissa",
            "marker": "marker",
        }
        while rest:
            m = re.match(r"\.([\w-]+)", rest)
            if m:
                pieces.append(m.group(1) + " class")
                rest = rest[m.end():]
                continue
            m = re.match(r"#([\w-]+)", rest)
            if m:
                pieces.append(m.group(1) + " id")
                rest = rest[m.end():]
                continue
            m = re.match(r"::([a-z-]+)", rest)
            if m:
                pieces.append(pseudo_elem.get(
                    m.group(1),
                    m.group(1).replace("-", " ")))
                rest = rest[m.end():]
                continue
            m = re.match(r":([a-z-]+)(?:\(([^)]*)\))?", rest)
            if m:
                name, arg = m.group(1), m.group(2)
                if name in ("nth-child", "nth-of-type") \
                        and arg:
                    arg = arg.strip()
                    if arg == "odd":
                        pieces.append("odd number wala child")
                    elif arg == "even":
                        pieces.append("even number wala child")
                    elif arg.isdigit():
                        pieces.append(arg + "va child")
                    else:
                        pieces.append(
                            arg.replace("+", " plus ")
                               .replace("-", " minus ")
                            + " wala child")
                elif name in ("not", "is", "where",
                              "has") and arg:
                    inner = _css_selector(arg.strip())
                    if inner is None:
                        return None
                    label = {"not": "ke alawa",
                             "is": "mein se",
                             "where": "mein se",
                             "has": "jiske andar"}[name]
                    pieces.append(label + " " + inner)
                elif name in pseudo_par:
                    pieces.append(pseudo_par[name])
                else:
                    pieces.append(
                        name.replace("-", " ") + " par")
                rest = rest[m.end():]
                continue
            m = re.match(
                r"\[([\w-]+)(?:([~|^$*]?=)"
                r"['\"]?([^'\]\"]+)['\"]?)?\]", rest)
            if m:
                attr, op, val = m.groups()
                if not op:
                    pieces.append(attr + " wala")
                else:
                    how = {"=": "value " + val + " wala",
                           "^=": val + " se shuru wala",
                           "$=": val + " par khatm wala",
                           "*=": "mein " + val + " wala",
                           "~=": "shabdon mein " + val
                                 + " wala",
                           "|=": val + " ya " + val
                                 + " dash wala"}[op]
                    pieces.append(attr + " " + how)
                rest = rest[m.end():]
                continue
            return None
        if not pieces:
            return None
        return " ".join(pieces)

    def _css_selector(selector):
        selector = selector.strip()
        if not selector or len(selector) > 140:
            return None
        if selector.startswith("@"):
            name = selector[1:].split()[0]
            return name.replace("-", " ")
        groups = []
        for group in selector.split(","):
            group = group.strip()
            if not group:
                return None
            # Combinator aur descendant alag karo; bracket
            # ke andar ke space se mat todo.
            tokens = re.split(
                r"\s*([>+~])\s*|\s+(?![^\[]*\])", group)
            parts = []
            pending = None
            for tok in tokens:
                if tok is None:
                    if pending is None and parts:
                        pending = "ke andar"
                    continue
                if tok in (">", "+", "~"):
                    pending = {">": "ke seedhe andar",
                               "+": "ke turant baad wala",
                               "~": "ke baad wala"}[tok]
                    continue
                spoken = _css_compound(
                    tok, allow_bare=(
                        len(selector.split(",")) == 1
                        and len(tokens) == 1))
                if spoken is None:
                    return None
                if parts and pending:
                    parts.append(pending)
                elif parts:
                    parts.append("ke andar")
                parts.append(spoken)
                pending = None
            if not parts or len(parts) > 13:
                return None
            groups.append(" ".join(parts))
        return " aur ".join(groups)

    def _css_rule_repl(match):
        selector, body = match.group(1), match.group(2)
        # Selector se pehle wala aam text (line ki
        # shuruaat ya vaakya) rule ka hissa nahi hai:
        # aakhri line/semicolon ke baad wala hissa hi
        # selector maano, pehle wala vaise hi rakho.
        cut = max(selector.rfind("\n"),
                  selector.rfind(";"))
        prefix = ""
        if cut >= 0:
            prefix = selector[:cut + 1]
            selector = selector[cut + 1:]
        decls = []
        for chunk in body.split(";"):
            chunk = chunk.strip()
            if not chunk:
                continue
            if ":" not in chunk:
                return match.group(0)
            prop, _, val = chunk.partition(":")
            prop = prop.strip().lower()
            if prop.startswith("--"):
                if not re.fullmatch(r"--[\w-]+", prop):
                    return match.group(0)
                spoken_prop = (prop[2:].replace("-", " ")
                               + " variable")
            elif prop in _css_props:
                spoken_prop = prop.replace("-", " ")
            else:
                return match.group(0)
            if not val.strip():
                return match.group(0)
            decls.append(spoken_prop + " "
                         + _css_value(val))
        if not decls:
            return match.group(0)
        spoken_sel = _css_selector(selector)
        if spoken_sel is None:
            # Selector se pehle prose/@media/@keyframes
            # wala hissa chipka ho sakta hai ("media
            # query, ... par, .nav", "CSS mein .btn"):
            # shuru ke shabd ek-ek karke chhodkar asal
            # selector dhoondo, chhoda hissa vaise hi
            # aage rakho.
            words = list(re.finditer(r"\S+", selector))
            for i in range(1, len(words)):
                cand = selector[words[i].start():]
                spoken_sel = _css_selector(cand)
                if spoken_sel is not None:
                    prefix += selector[:words[i].start()]
                    break
        if spoken_sel is None:
            return match.group(0)
        return (prefix + spoken_sel + ", "
                + ", ".join(decls) + " ; ")

    def _css_media_repl(match):
        cond = match.group(1).strip()
        cond = re.sub(r"\(([\w-]+)\s*:\s*([^)]+)\)",
                      lambda m: m.group(1).replace(
                          "-", " ") + " " + _css_value(
                          m.group(2)), cond)
        cond = cond.replace(" and ", " aur ")
        cond = re.sub(r"\s*,\s*", " ya ", cond)
        return "media query, " + cond + " par, "

    def _css_supports_repl(match):
        cond = match.group(1).strip()
        cond = re.sub(r"\(([\w-]+)\s*:\s*([^)]+)\)",
                      lambda m: m.group(1).replace(
                          "-", " ") + " " + _css_value(
                          m.group(2)), cond)
        return "supports, " + cond + " ho to, "

    # Ganit wala square-bracket samooh scope-ant ke bina
    # bolta tha: S = n/2 [2a + (n-1)d] mein "n by 2 2 a plus
    # bracket n minus 1 guna d" (bracket kahan khatm, guna
    # bhi gayab), 2[y+3]/P = 2[l+b] mein sirf "2 y plus 3",
    # [x+1][x-1] mein dusra hissa regex class "x se 1 tak"
    # ban jata tha. Sirf pakka samooh pakdo: andar +/-
    # operator, comma/quote/colon nahi, aur pehle ank/)/
    # ] ho (guna bracket ... poora) ya shuru/( ke baad
    # aage dusra bracket/operator/barabar ho (bracket ...
    # poora). arr[i+1] index (pehle akshar), a = [b+c] list,
    # [0, 1] interval, [a-z] regex class aur [Note] nahi
    # phanste. Band bracket se chipka akshar/ank ho to
    # guna jodo (1/2[a+b]h).
    def _square_group(text):
        out, i = [], 0
        while i < len(text):
            if text[i] != "[":
                out.append(text[i]); i += 1; continue
            close = text.find("]", i + 1, i + 80)
            if close < 0:
                out.append(text[i]); i += 1; continue
            inner = text[i + 1:close].strip()
            prev = text[:i].rstrip()
            prev_ch = prev[-1] if prev else ""
            nxt = text[close + 1:close + 2]
            nxt_ns = text[close + 1:].lstrip()[:1]
            ok = (
                inner and len(inner) <= 60
                and re.search(r"[A-Za-z0-9)]\s*[+\-]\s*"
                              r"[A-Za-z0-9(]", inner)
                and not re.search(r"[,;:'\"\[\]{}=<>]", inner)
                and re.fullmatch(r"[A-Za-z0-9\s+\-*/^().]+",
                                 inner))
            # dp[i-1][j-1] ka dusra bracket index hai, guna
            # nahi: pehle naam + [...] ki chain ho to chhodo,
            # index niyam baad mein sahi bolega. [x+1][x-1]
            # mein naam nahi hai, guna barkarar.
            if re.search(r"[A-Za-z_]\w*(?:\[[^\]]*\])+$", prev):
                out.append(text[i]); i += 1; continue
            guna = bool(prev_ch) and (prev_ch.isdigit()
                                      or prev_ch in ")]")
            standalone = (
                (not prev_ch or prev_ch == "(")
                and nxt_ns in "[+-*/="
                and not re.fullmatch(r"[A-Za-z]-[A-Za-z]",
                                     inner))
            if re.fullmatch(r"[A-Za-z0-9]-[A-Za-z0-9]",
                            inner) and nxt and nxt in "+*?{":
                ok = False
            if ok and (guna or standalone):
                out.append((" guna bracket " if guna
                            else " bracket ")
                           + inner + " poora"
                           + (" guna " if nxt.isalnum()
                              else " " if nxt == "["
                              else ""))
                i = close + 1
                continue
            out.append(text[i]); i += 1
        return "".join(out)
    # Rasayanik formula ke akshar asaman bolte the:
    # NaCl "en a C l", CaCO3 "C a C O 3", MgCl2 "M g C l 2",
    # Ca(OH)2 "C a O aitch whole 2", H2O(l) "aitch 2 big O
    # of l" aur NaCl(s) "of s" banta tha. Sirf pakka formula
    # pakdo: saare hisse asal element chinh hon aur chhota
    # akshar, ank, bracket-samooh ya charge mein se kuch ho.
    # Bade-akshar wale OK/US/PC/KI/CO/NO, akela Ca/Na/Pb,
    # Vitamin B12/D3, H2/O2, JavaScript, COVID19, MP3,
    # Class 10A, ratio/samay nahi phanste. Formula ke akshar
    # ek jaise shabdon mein bolo (en ay see el), (s)/(l)/
    # (g)/(aq) haalat shabdon mein, hydrate wala dot bhi.
    _elements = {
        "H", "He", "Li", "Be", "B", "C", "N", "O", "F", "Ne",
        "Na", "Mg", "Al", "Si", "P", "S", "Cl", "Ar", "K",
        "Ca", "Sc", "Ti", "V", "Cr", "Mn", "Fe", "Co", "Ni",
        "Cu", "Zn", "Ga", "Ge", "As", "Se", "Br", "Kr", "Rb",
        "Sr", "Y", "Zr", "Nb", "Mo", "Tc", "Ru", "Rh", "Pd",
        "Ag", "Cd", "In", "Sn", "Sb", "Te", "I", "Xe", "Cs",
        "Ba", "La", "Ce", "Pr", "Nd", "Pm", "Sm", "Eu", "Gd",
        "Tb", "Dy", "Ho", "Er", "Tm", "Yb", "Lu", "Hf", "Ta",
        "W", "Re", "Os", "Ir", "Pt", "Au", "Hg", "Tl", "Pb",
        "Bi", "Po", "At", "Rn", "Fr", "Ra", "Ac", "Th", "Pa",
        "U", "Np", "Pu", "Am", "Cm", "Bk", "Cf", "Es", "Fm",
        "Md", "No", "Lr", "Rf", "Db", "Sg", "Bh", "Hs", "Mt",
        "Ds", "Rg", "Cn", "Nh", "Fl", "Mc", "Lv", "Ts", "Og",
    }
    _letter_names = {
        "A": "ay", "B": "bee", "C": "see", "D": "dee",
        "E": "ee", "F": "eff", "G": "jee", "H": "aitch",
        "I": "eye", "J": "jay", "K": "kay", "L": "el",
        "M": "em", "N": "en", "O": "oh", "P": "pee",
        "Q": "kyoo", "R": "aar", "S": "ess", "T": "tee",
        "U": "you", "V": "vee", "W": "double you",
        "X": "ex", "Y": "why", "Z": "zed",
    }

    # Spreadsheet (Excel/Sheets) wala cell range colon samet
    # bachta tha: range A1:B10 "A 1:B 10", AA10:AB20 chipka,
    # SUM(A1:A10) mein colon, Sheet1!A1:B2 mein "Sheet1!",
    # 'My Sheet'!A1:B2 mein "not", $A$1:$B$10 mein "A 1 type
    # B 10" aur $A1/A$1 mein dollars chipka bolta tha. Sirf
    # pakka spreadsheet sandarbh pakdo: sheet-naam! wala,
    # $ absolute wala, jaane-maane Excel function ke andar
    # wala, barabar se shuru formula wala, ya range/cell/
    # column/row/sheet/Excel shabd ke paas wala. Column
    # 1-3 bade akshar, row 1 se shuru ank; A:B column-range
    # aur 1:10 row-range bhi sirf usi sandarbh mein. Q1:Q5
    # sawal, H2:O2 formula, ratio 3:2, samay 10:30, a:b,
    # URL/path wala A1:B2, chhota a1:b10, A0:B2, price $10
    # aur Class 10A nahi phanste. Range "se ... tak" bolo,
    # $ ko dollar bolo taaki likha roop samajh aaye.
    _cell = r"(\$?)([A-Z]{1,3})(\$?)([1-9]\d{0,6})"

    def _cell_words(m, base):
        parts = []
        if m.group(base):
            parts.append("dollar")
        parts.append(" ".join(m.group(base + 1)))
        if m.group(base + 2):
            parts.append("dollar")
        parts.append(m.group(base + 3))
        return " ".join(parts)

    def _sheet_range_repl(m):
        sheet = m.group(1).strip("'")
        spoken = sheet + ", " + _cell_words(m, 2)
        if m.group(7):
            spoken += " se " + _cell_words(m, 6) + " tak"
        return spoken

    # Sankshipt + usi ka poora shabd dohra bolta tha:
    # "etc. vagera" -> "vagera vagera", "Dr. doctor Sharma"
    # -> "Doctor doctor Sharma", "Fig. figure 2", "vs.
    # versus", "approx. lagbhag", "dept. department",
    # "Jan. January" bhi. Bina dot wala roop bhi (etc vagera,
    # vs versus, fig figure) aur beech comma wala (etc.,
    # vagera) bhi. Poora shabd turant baad ho to sankshipt
    # hata do, poora shabd hi bolo; chain (etc. etc. vagera)
    # bhi ek. Asal dohra shabd (doctor doctor, very very,
    # ha ha), akela sankshipt (etc. sab, Dr. Sharma) aur
    # "no number" (no = nahi) nahi phanste — no/co/ave/rd
    # sirf dot wale roop mein.
    for _abbr, _full in (
            ("etc", "vagera"), ("vs", "versus"),
            ("approx", "lagbhag|approximately"),
            ("fig", "figure"), ("figs", "figures"),
            ("ref", "reference"), ("refs", "references"),
            ("dr", "doctor"), ("mr", "mister"),
            ("mrs", "missis|missus"), ("ms", "miss"),
            ("prof", "professor"), ("dept", "department"),
            ("govt", "government"), ("univ", "university"),
            ("vol", "volume"), ("ch", "chapter"),
            ("sec", "section"), ("eq", "equation"),
            ("sr", "senior"), ("jr", "junior"),
            ("st", "street|saint"), ("smt", "shrimati"),
            ("est", "estimated|estimate"),
            ("max", "maximum"), ("min", "minimum"),
            ("inc", "incorporated"), ("ltd", "limited"),
            ("bros", "brothers"),
            ("jan", "january"), ("feb", "february"),
            ("mar", "march"), ("apr", "april"),
            ("jun", "june"), ("jul", "july"),
            ("aug", "august"), ("sep", "september"),
            ("sept", "september"), ("oct", "october"),
            ("nov", "november"), ("dec", "december")):
        text = re.sub(
            r"\b(?:%s\.?\s*,?\s+)+(?=(?:%s)\b)"
            % (_abbr, _full), "", text, flags=re.I)
    for _abbr, _full in (("no", "number"), ("co", "company"),
                         ("ave", "avenue"), ("rd", "road")):
        text = re.sub(
            r"\b(?:%s\.\s*,?\s+)+(?=%s\b)"
            % (_abbr, _full), "", text, flags=re.I)

    # Ikai sankshipt + usi ka poora shabd dohra bolta tha:
    # "Rs 500 rupees" -> "500 rupees rupees", "5 km
    # kilometres" -> "5 kilometre kilometres", "Rs. rupees
    # 500"/"km kilometres 5"/"kg kilograms 2" vaise ke
    # vaise bachte the, "5 km/h kilometres per hour" aur
    # "5 sq m square metres" poora dohra bolta tha. Poora
    # shabd saath ho (beech mein ank ho tab bhi) to sankshipt
    # hata do. Poora+poora roop bhi ek karo: "2 litre
    # litres", "50 percent percent", "5 feet feet".
    # Akela sankshipt (5 km, Rs 500), "length in inches"
    # (in = mein, isliye bare in nahi), "second second"
    # (pehla ordinal ho sakta hai) aur asal dohra shabd
    # (doctor doctor, very very) nahi phanste.
    _unit_pairs = (
        ("rs", r"rupees?|rupaye?"), ("inr", r"rupees?"),
        ("km", r"kilometres?|kilometers?"),
        ("cm", r"centimetres?|centimeters?"),
        ("mm", r"millimetres?|millimeters?"),
        ("nm", r"nanometres?|nanometers?"),
        ("m", r"metres?|meters?"),
        ("kg", r"kilograms?"), ("mg", r"milligrams?"),
        ("g", r"grams?"), ("ml", r"millilitres?|milliliters?"),
        ("kl", r"kilolitres?|kiloliters?"),
        ("l", r"litres?|liters?"),
        ("sec", r"seconds?"), ("secs", r"seconds?"),
        ("s", r"seconds?"),
        ("min", r"minutes?"), ("mins", r"minutes?"),
        ("hr", r"hours?"), ("hrs", r"hours?"), ("h", r"hours?"),
        ("ft", r"feet|foot"), ("yd", r"yards?"),
        ("mi", r"miles?"),
        ("w", r"watts?"), ("kw", r"kilowatts?"),
        ("mw", r"megawatts?"), ("v", r"volts?"),
        ("hz", r"hertz"), ("khz", r"kilohertz"),
        ("mhz", r"megahertz"), ("ghz", r"gigahertz"),
        ("kb", r"kilobytes?"), ("mb", r"megabytes?"),
        ("gb", r"gigabytes?"), ("tb", r"terabytes?"),
        ("cal", r"calories?"), ("kcal", r"kilocalories?"),
        ("pa", r"pascals?"), ("rpm", r"revolutions per minute"),
    )
    # Pehle chipke hue jode (km/h, sq m) — inke hisse alag
    # niyam se aadhe na bachein.
    for _abbr, _full in (
            (r"km\s*/\s*h(?:r)?", r"kilometres? per hour|kilometers? per hour"),
            ("kmph", r"kilometres? per hour|kilometers? per hour"),
            (r"m\s*/\s*s", r"metres? per second|meters? per second"),
            (r"sq\.?\s*m", r"square metres?|square meters?"),
            (r"sq\.?\s*km", r"square kilometres?|square kilometers?"),
            (r"sq\.?\s*ft", r"square feet|square foot"),
            (r"cu\.?\s*m", r"cubic metres?|cubic meters?"),
            (r"in\.", r"inches|inch")):
        text = re.sub(
            r"\b(?:%s\s*,?\s+)+(?=(?:%s)\b)"
            % (_abbr, _full), "", text, flags=re.I)
    for _abbr, _full in _unit_pairs:
        # Sankshipt + ank + poora shabd: Rs 500 rupees.
        text = re.sub(
            r"\b%s\.?\s+(\d[\d,]*(?:\.\d+)?)\s+(?=(?:%s)\b)"
            % (_abbr, _full), r"\1 ", text, flags=re.I)
        # Sankshipt + poora shabd: 5 km kilometres,
        # Rs. rupees 500, chain km km kilometres bhi.
        text = re.sub(
            r"\b(?:%s\.?\s*,?\s+)+(?=(?:%s)\b)"
            % (_abbr, _full), "", text, flags=re.I)
        # Ank + sankshipt + sankshipt: 5 km km.
        text = re.sub(
            r"(\d[\d,]*(?:\.\d+)?\s+%s\.?)\s+%s\.?\b"
            % (_abbr, _abbr), r"\1", text, flags=re.I)
    # Degree wala dohraav: 30 °C degree celsius.
    text = re.sub(r"°\s*C\b\s+degree\s+celsius\b",
                  " degree Celsius", text, flags=re.I)
    text = re.sub(r"°\s*F\b\s+degree\s+fahrenheit\b",
                  " degree Fahrenheit", text, flags=re.I)
    # Poora shabd + wahi poora shabd (ekvachan/bahuvachan):
    # 2 litre litres, 50 percent percent, 5 feet feet.
    for _full in (
            r"rupees?", r"dollars?", r"euros?", r"pounds?", "yen",
            r"kilometres?|kilometers?", r"centimetres?|centimeters?",
            r"millimetres?|millimeters?", r"metres?|meters?",
            r"kilograms?", r"milligrams?", r"grams?",
            r"millilitres?|milliliters?", r"litres?|liters?",
            r"tonnes?", r"minutes?", r"hours?",
            r"inches|inch", "feet|foot", r"yards?", r"miles?",
            "percent", "celsius", "fahrenheit",
            r"watts?", r"kilowatts?", r"volts?", "hertz",
            r"kilohertz", r"megahertz", r"gigahertz",
            r"kilobytes?", r"megabytes?", r"gigabytes?",
            r"terabytes?", r"bytes?", r"calories?",
            r"pascals?", r"newtons?", r"joules?", r"amperes?"):
        text = re.sub(
            r"\b(%s)\s+(?:%s)\b" % (_full, _full),
            r"\1", text, flags=re.I)
    # Chipka poora joda dohra: kilometres per hour
    # kilometres per hour, square metres square metres.
    for _full in (r"kilometres? per hour|kilometers? per hour",
                  r"metres? per second|meters? per second",
                  r"square metres?|square meters?",
                  r"square kilometres?|square kilometers?",
                  r"square feet|square foot",
                  r"cubic metres?|cubic meters?",
                  r"degree celsius", r"degree fahrenheit"):
        text = re.sub(
            r"\b(%s)\s+(?:%s)\b" % (_full, _full),
            r"\1", text, flags=re.I)
    # Chipka ank-ikai + poora shabd dohra bolta tha:
    # "5km kilometres" -> "5 kilometre kilometres",
    # "5ft feet", "30min minutes", "100g grams",
    # "2L litres", "5v volts", "500Rs rupees",
    # "5km/h kilometres per hour" poora dohra,
    # "5sq m square metres" mein "s q m" bachta tha,
    # "5sec seconds" mein sec guna ban jata tha,
    # "6in inches" mein "i n" bachta tha. Sankshipt
    # ank se chipka ho tab bhi poora shabd saath ho to
    # sankshipt hata do. Akela chipka roop (5km, Rs.500,
    # 5G network, 90s music, 10am) nahi phansta kyunki
    # poora shabd turant baad chahiye.
    for _abbr, _full in (
            (r"km\s*/\s*h(?:r)?", r"kilometres? per hour|kilometers? per hour"),
            ("kmph", r"kilometres? per hour|kilometers? per hour"),
            (r"m\s*/\s*s", r"metres? per second|meters? per second"),
            (r"sq\.?\s*km", r"square kilometres?|square kilometers?"),
            (r"sq\.?\s*ft", r"square feet|square foot"),
            (r"sq\.?\s*m", r"square metres?|square meters?"),
            (r"cu\.?\s*m", r"cubic metres?|cubic meters?"),
            (r"in\.?", r"inches|inch")):
        text = re.sub(
            r"(\d[\d,]*(?:\.\d+)?)\s*%s\s*,?\s+(?=(?:%s)\b)"
            % (_abbr, _full), r"\1 ", text, flags=re.I)
    for _abbr, _full in _unit_pairs:
        # Ank chipka sankshipt + poora shabd: 5km kilometres.
        text = re.sub(
            r"(\d[\d,]*(?:\.\d+)?)%s\.?\s*,?\s+(?=(?:%s)\b)"
            % (_abbr, _full), r"\1 ", text, flags=re.I)
        # Sankshipt chipka ank + poora shabd: Rs.500 rupees,
        # INR500 rupees. Ek-akshar sankshipt (H2O, V5, M5)
        # nahi pakda jata.
        if len(_abbr) >= 2:
            text = re.sub(
                r"\b%s\.?(\d[\d,]*(?:\.\d+)?)\s*,?\s+(?=(?:%s)\b)"
                % (_abbr, _full), r"\1 ", text, flags=re.I)
    # Rs ank /- poora shabd: Rs 500/- rupees, Rs.500/- rupees.
    text = re.sub(
        r"\b(?:rs|inr)\.?\s*(\d[\d,]*(?:\.\d+)?)\s*/-\s*,?\s+"
        r"(?=rupees?\b)", r"\1 ", text, flags=re.I)
    # per cent + percent dohra: 50 per cent percent,
    # percent per cent, per cent per cent. Beech mein
    # shabd ho (per cent matlab percent) to nahi phansta.
    text = re.sub(
        r"\b(per\s+cent|percent)\s+(?:per\s+cent|percent)\b",
        r"\1", text, flags=re.I)

    text = re.sub(
        r"(?<![\w/\\])('[^'\n]{1,40}'|[A-Za-z_]\w{0,40})!"
        + _cell + r"(?:\s*:\s*" + _cell + r")?"
        r"(?![A-Za-z0-9_])",
        _sheet_range_repl, text)

    def _dollar_range_repl(m):
        spoken = _cell_words(m, 1)
        if m.group(6):
            spoken += " se " + _cell_words(m, 5) + " tak"
        return spoken

    # $ wala roop akele bhi pakka spreadsheet hai; bina $
    # wala aam A1 yahan nahi pakdo (cell A1 purana roop).
    text = re.sub(
        r"(?<![\w/\\.:])" + _cell
        + r"(?:\s*:\s*" + _cell + r")?(?![A-Za-z0-9_])",
        lambda m: (_dollar_range_repl(m)
                   if "$" in m.group(0) else m.group(0)),
        text)

    def _plain_range_repl(m):
        return (_cell_words(m, 1) + " se "
                + _cell_words(m, 5) + " tak")

    _excel_funcs = (
        r"SUM|AVERAGE|COUNT|COUNTA|COUNTIF|COUNTIFS|MAX|MIN|"
        r"SUMIF|SUMIFS|AVERAGEIF|VLOOKUP|HLOOKUP|XLOOKUP|"
        r"INDEX|MATCH|IF|AND|OR|PRODUCT|MEDIAN|MODE|STDEV|"
        r"VAR|LARGE|SMALL|RANK|ROUND|ABS|SQRT|POWER")
    text = re.sub(
        r"\b(?:" + _excel_funcs + r")\s*\([^()\n]{0,60}?"
        r"(?<![\w/\\.:])" + _cell + r"\s*:\s*" + _cell
        + r"(?![A-Za-z0-9_])",
        lambda m: m.group(0)[:m.start(1) - m.start()]
        + _plain_range_repl(m), text)
    # Barabar se shuru formula wala range: =A1:B10.
    text = re.sub(
        r"(?<![\w/\\.:])=\s*" + _cell + r"\s*:\s*" + _cell
        + r"(?![A-Za-z0-9_])",
        lambda m: "= " + _plain_range_repl(m), text)

    _sheet_ctx = re.compile(
        r"\b(?:range|cell|cells|column|columns|row|rows|"
        r"sheet|sheets|excel|spreadsheet|select|"
        + _excel_funcs + r")\b", re.I)

    def _ctx_range_repl(m):
        window = (text[max(0, m.start() - 45):m.start()]
                  + " " + text[m.end():m.end() + 45])
        if not _sheet_ctx.search(window):
            return m.group(0)
        return _plain_range_repl(m)

    text = re.sub(
        r"(?<![\w/\\.:])" + _cell + r"\s*:\s*" + _cell
        + r"(?![A-Za-z0-9_])",
        _ctx_range_repl, text)

    def _ctx_col_row_repl(m):
        window = (text[max(0, m.start() - 45):m.start()]
                  + " " + text[m.end():m.end() + 45])
        if not _sheet_ctx.search(window):
            return m.group(0)
        left, right = m.group(1), m.group(2)
        if left.isalpha():
            left, right = " ".join(left), " ".join(right)
        return left + " se " + right + " tak"

    # A:B column-range / 1:10 row-range sirf column/row/
    # range/sheet sandarbh mein; a:b aur samay nahi phanste.
    text = re.sub(
        r"(?<![\w/\\.:])([A-Z]{1,3})\s*:\s*([A-Z]{1,3})"
        r"(?![A-Za-z0-9_])",
        _ctx_col_row_repl, text)
    text = re.sub(
        r"(?<![\w/\\.:])([1-9]\d{0,6})\s*:\s*([1-9]\d{0,6})"
        r"(?![A-Za-z0-9_])",
        lambda m: (_ctx_col_row_repl(m)
                   if re.search(r"\b(?:row|rows|range)\b",
                                text[max(0, m.start() - 45):
                                     m.start()]
                                + " "
                                + text[m.end():m.end() + 45],
                                re.I)
                   and not re.search(
                       r"\b(?:samay|time|baje|score|ratio|"
                       r"anupaat)\b",
                       text[max(0, m.start() - 45):m.start()]
                       + " " + text[m.end():m.end() + 45],
                       re.I)
                   else m.group(0)),
        text)

    # Hex rang code chem/ikai niyamon se bigad jata tha:
    # #FF0000 "hash E, F, F eff 0000", #C2185B "hash see
    # 2185 bee", #00FF00 "number 00 eff eff 00" aur
    # #2196F3 "number 2196 eff 3" bolta tha. Isliye
    # formula niyam se pehle hi pakka hex rang (6/8 ank,
    # ya a-f wala 3/4 ank) akshar-ank shabdon mein bolo.
    # CSS brace ke andar wala rang chhodo, use CSS niyam
    # "hex color ..." bolta hai. room #5, #physics,
    # #include aur C# hex rang nahi hain, nahi phanste.
    _digit_names = {
        "0": "zero", "1": "one", "2": "two", "3": "three",
        "4": "four", "5": "five", "6": "six", "7": "seven",
        "8": "eight", "9": "nine",
    }

    def _hex_color_repl(match):
        before = text[:match.start()]
        if before.rfind("{") > before.rfind("}"):
            return match.group(0)
        body = match.group(1)
        if len(body) in (3, 4) and not re.search(
                r"[A-Fa-f]", body):
            return match.group(0)
        return "hash " + " ".join(
            _letter_names[c.upper()] if c.isalpha()
            else _digit_names[c] for c in body)

    text = re.sub(
        r"(?<!\w)#([0-9A-Fa-f]{8}|[0-9A-Fa-f]{6}"
        r"|[0-9A-Fa-f]{3,4})(?![0-9A-Za-z])",
        _hex_color_repl, text)

    def _chem_spoken(body):
        # (spoken, element-count, has-lower, has-digit,
        #  has-paren) ya None agar asal formula na ho.
        words, count, i = [], 0, 0
        has_lower = has_digit = has_paren = False
        while i < len(body):
            ch = body[i]
            if ch == "(":
                close = body.find(")", i + 1)
                if close < 0:
                    return None
                inner = _chem_spoken(body[i + 1:close])
                if inner is None or inner[1] == 0:
                    return None
                words.extend(inner[0])
                count += inner[1]
                has_lower = has_lower or inner[2]
                has_digit = has_digit or inner[3]
                has_paren = True
                i = close + 1
                digits = ""
                while i < len(body) and body[i].isdigit():
                    digits += body[i]
                    i += 1
                if digits:
                    words.extend(("whole", digits))
                    has_digit = True
                continue
            if ch.isdigit():
                digits = ""
                while i < len(body) and body[i].isdigit():
                    digits += body[i]
                    i += 1
                if count == 0:
                    return None
                words.append(digits)
                has_digit = True
                continue
            if not ch.isupper():
                return None
            two = body[i:i + 2]
            if len(two) == 2 and two in _elements:
                symbol, i = two, i + 2
                has_lower = True
            elif ch in _elements and not (
                    i + 1 < len(body)
                    and body[i + 1].islower()):
                symbol, i = ch, i + 1
            else:
                return None
            words.extend(_letter_names[c]
                         for c in symbol.upper())
            count += 1
        return words, count, has_lower, has_digit, has_paren

    def _chem_repl(match):
        coeff = match.group(1) or ""
        parsed = _chem_spoken(match.group(2))
        if parsed is None:
            return match.group(0)
        words, count, has_lower, has_digit, has_paren = parsed
        charge = match.group(3) or ""
        hydrate = match.group(5) or ""
        pakka = (
            (count >= 2
             and (has_lower or has_digit or has_paren))
            or charge
            or (coeff and has_lower)
            or (count == 1 and has_lower and has_digit))
        if not pakka:
            return match.group(0)
        spoken = ([coeff] if coeff else []) + list(words)
        if charge:
            digits = "".join(c for c in charge if c.isdigit())
            spoken.extend(
                ([digits] if digits else [])
                + ["plus" if "+" in charge else "minus"])
        if hydrate:
            rest = _chem_spoken(hydrate[1:].lstrip("0123456789"))
            if rest is None:
                return match.group(0)
            number = re.match(r"\d+", hydrate[1:]).group(0)
            spoken.extend(["dot", number] + list(rest[0]))
        state = match.group(4) or ""
        if state:
            spoken[-1] += ","
            spoken.append({
                "(s)": "solid", "(l)": "liquid",
                "(g)": "gas",
                "(aq)": "aqueous solution",
            }[state])
        return " ".join(spoken)

    text = re.sub(
        # # ke baad wala hex rang formula nahi hai:
        # #FF0000/#C2185B/#00FF00 chem rule se "eff eff
        # 0000/see 2185 bee" bante the, isliye # ko
        # peeche wale chinhon mein rakho; hex rang wala
        # niyam aage use "hash F, F, 0..." bolta hai.
        r"(?<![A-Za-z0-9_/@.#])(\d+)?"
        r"((?:\([A-Z][A-Za-z0-9]*\)\d*|[A-Z][a-z]?\d*)+)"
        r"(\^\d*[+-]|\(\d+[+-]\)"
        r"|[+-](?=$|[\s,;:!?)\]]))?"
        r"(\((?:s|l|g|aq)\))?"
        r"([\u00b7.]\d+"
        r"(?:\([A-Z][A-Za-z0-9]*\)\d*|[A-Z][a-z]?\d*)+)?"
        r"(?![A-Za-z0-9_/@])(?!\.[A-Za-z])",
        _chem_repl, text)

    # Akela element chinh sandarbh mein vaise ka vaisa bachta
    # tha: "Ca ka symbol" mein Ca "ka", "Na matlab sodium"
    # mein Na "na", "Pb lead hai" mein Pb chipka bolta tha.
    # Sirf pakka rasayanik sandarbh pakdo: symbol/element ke
    # baad, "ka symbol/atomic number/matlab/ek element/
    # group" se pehle, sahi element-naam ke saath, periodic
    # table/atomic number ke paas, ya teen+ chinhon ki list.
    # In/As/At/He/No/Be jaise angrezi shabd akele nahi
    # phanste, OK/US/PC, Class 10A, ratio/samay bhi nahi.
    _el_alt = "|".join(sorted(_elements, key=len, reverse=True))
    _el_names = {
        "hydrogen": "H", "helium": "He", "lithium": "Li",
        "beryllium": "Be", "boron": "B", "carbon": "C",
        "nitrogen": "N", "oxygen": "O", "fluorine": "F",
        "neon": "Ne", "sodium": "Na", "magnesium": "Mg",
        "aluminium": "Al", "aluminum": "Al", "silicon": "Si",
        "phosphorus": "P", "sulfur": "S", "sulphur": "S",
        "chlorine": "Cl", "argon": "Ar", "potassium": "K",
        "calcium": "Ca", "iron": "Fe", "copper": "Cu",
        "zinc": "Zn", "silver": "Ag", "tin": "Sn",
        "iodine": "I", "barium": "Ba", "tungsten": "W",
        "platinum": "Pt", "gold": "Au", "mercury": "Hg",
        "lead": "Pb", "uranium": "U",
    }

    def _el_spoken(sym):
        return " ".join(_letter_names[c] for c in sym.upper())

    def _el_context_repl(match):
        return match.group(1) + _el_spoken(match.group(2))

    text = re.sub(
        r"\b((?:symbol|element|chinh|tatva|"
        r"periodic table (?:mein|me|in)|"
        r"atomic number)\s*[:\-]?\s*)(" + _el_alt + r")"
        r"(?![A-Za-z0-9])",
        _el_context_repl, text, flags=re.I)
    text = re.sub(
        r"(?<![A-Za-z0-9_])(" + _el_alt + r")"
        r"(?=\s+(?:ka\s+(?:symbol|atomic number|chinh)|"
        r"matlab\b|ek\s+element\b|group\s+\d|"
        r"periodic table\b))",
        lambda m: _el_spoken(m.group(1)), text)

    def _el_name_repl(match):
        sym, name = match.group(1), match.group(2)
        if _el_names.get(name.lower()) != sym:
            return match.group(0)
        return _el_spoken(sym) + " " + name

    text = re.sub(
        r"(?<![A-Za-z0-9_])(" + _el_alt + r")\s+("
        + "|".join(_el_names) + r")\b",
        _el_name_repl, text, flags=re.I)

    def _el_list_repl(match):
        body = match.group(0)
        syms = re.findall(
            r"(?<![A-Za-z0-9_])(" + _el_alt + r")"
            r"(?![A-Za-z0-9])", body)
        english = {"In", "As", "At", "He", "Be", "No",
                   "Am", "Pa", "La", "Ma"}
        if len(syms) < 3:
            return body
        if all(s in english or len(s) == 1 for s in syms):
            return body
        return re.sub(
            r"(?<![A-Za-z0-9_])(" + _el_alt + r")"
            r"(?![A-Za-z0-9])",
            lambda m: _el_spoken(m.group(1)), body)

    text = re.sub(
        r"(?<![A-Za-z0-9_])(?:" + _el_alt + r")"
        r"(?:\s*,\s*(?:" + _el_alt + r"))+"
        r"(?:\s+(?:aur|and)\s+(?:" + _el_alt + r"))?"
        r"(?![A-Za-z0-9])",
        _el_list_repl, text)
    text = _square_group(text)

    # Regex pattern vaise ka vaisa bachta tha: ^\d{10}$
    # "power backslash d kul 10 baar dollars", \d+ "backslash
    # d plus", [A-Z][a-z]+ mein chipka "taka se", .* mein star
    # gayab, \bword\b mein seema gayab ho jati thi. Sirf pakka
    # regex roop pakdo: \d \w \s \b jaise escape, ^...$ bandha
    # pattern, class ke baad quantifier, .* , ya re.match /
    # r'...' ke andar wala pattern. colou?r / x* jaisa kamzor
    # roop sirf tab jab line mein regex/pattern/spelling shabd
    # ho. Prose "2 * 3", "a+b", "price $10", "Note: color"
    # nahi phanste.
    def _regex_class_words(inner):
        neg = inner.startswith("^")
        if neg:
            inner = inner[1:]
        parts = []
        i = 0
        esc = {"d": "ank", "w": "akshar ya ank", "s": "space",
               "D": "ank ke alawa", "W": "akshar-ank ke alawa",
               "S": "space ke alawa", ".": "dot", "-": "dash"}
        while i < len(inner):
            c = inner[i]
            if c == "\\" and i + 1 < len(inner):
                parts.append(esc.get(inner[i + 1], inner[i + 1]))
                i += 2
            elif (i + 2 < len(inner) and inner[i + 1] == "-"
                  and inner[i + 2] != "]"):
                lo, hi = c, inner[i + 2]
                if lo.isupper() and hi.isupper():
                    parts.append("bade akshar %s se %s tak"
                                 % (lo, hi))
                elif lo.islower() and hi.islower():
                    parts.append("chhote akshar %s se %s tak"
                                 % (lo, hi))
                elif lo.isdigit() and hi.isdigit():
                    parts.append("ank %s se %s tak" % (lo, hi))
                else:
                    parts.append("%s se %s tak" % (lo, hi))
                i += 3
            else:
                parts.append(c)
                i += 1
        body = " ya ".join(parts)
        if neg:
            return body + " ke alawa koi bhi ek akshar"
        return body + " mein se koi ek"

    def _regex_words(pat):
        out = []
        i = 0
        esc = {"d": "ank", "D": "ank ke alawa koi akshar",
               "w": "akshar ya ank",
               "W": "akshar-ank ke alawa koi akshar",
               "s": "space", "S": "space ke alawa koi akshar",
               "b": "shabd ki seema", "B": "shabd ke beech",
               ".": "dot", "\\": "backslash", "n": "nayi line",
               "t": "tab", "r": "carriage return",
               "A": "string ki shuruaat", "Z": "string ka aakhir"}
        while i < len(pat):
            c = pat[i]
            if c == "^" and (i == 0 or pat[i - 1] in "(|"):
                out.append("shuru se")
                i += 1
            elif c == "$" and (i == len(pat) - 1
                               or pat[i + 1] in ")|"):
                out.append("aakhir tak")
                i += 1
            elif c == "\\" and i + 1 < len(pat):
                nxt = pat[i + 1]
                if nxt.isdigit() and nxt != "0":
                    out.append("pehle wala group %s phir se"
                               % nxt)
                else:
                    out.append(esc.get(nxt, nxt))
                i += 2
            elif c == "[":
                j = pat.find("]", i + 1)
                if j == -1:
                    out.append(c)
                    i += 1
                else:
                    out.append(_regex_class_words(pat[i + 1:j]))
                    i = j + 1
            elif c == "(":
                # group: andar ka hissa alag shabdon mein,
                # | par "ya" banta hai
                depth = 1
                j = i + 1
                while j < len(pat) and depth:
                    if pat[j] == "\\":
                        j += 1
                    elif pat[j] == "(":
                        depth += 1
                    elif pat[j] == ")":
                        depth -= 1
                    j += 1
                inner = pat[i + 1:j - 1]
                named = re.match(r"\?P<(\w+)>", inner)
                if named:
                    inner = inner[named.end():]
                    prefix = named.group(1) + " naam wala group, "
                elif inner.startswith("?:"):
                    inner = inner[2:]
                    prefix = "group, "
                elif inner.startswith("?="):
                    inner = inner[2:]
                    prefix = "aage dekh kar, "
                elif inner.startswith("?!"):
                    inner = inner[2:]
                    prefix = "aage ye na ho, "
                else:
                    prefix = "group, "
                alts = [a for a in inner.split("|")]
                out.append(prefix + " ya ".join(
                    _regex_words(a) for a in alts))
                i = j
            elif c == ".":
                out.append("koi bhi ek akshar")
                i += 1
            elif c in "+*?":
                q = {"+": "ek ya zyada baar",
                     "*": "zero ya zyada baar",
                     "?": "ho ya na ho"}[c]
                if out:
                    out[-1] = out[-1] + ", " + q
                else:
                    out.append(q)
                i += 1
                if i < len(pat) and pat[i] == "?":
                    i += 1  # lazy chinh, matlab wahi
            elif c == "{":
                m = re.match(r"\{(\d+)(?:,(\d*))?\}", pat[i:])
                if not m:
                    out.append(c)
                    i += 1
                else:
                    if m.group(2) is None:
                        q = "kul %s baar" % m.group(1)
                    elif m.group(2) == "":
                        q = "kam se kam %s baar" % m.group(1)
                    else:
                        q = "%s se %s baar" % (m.group(1),
                                               m.group(2))
                    if out:
                        out[-1] = out[-1] + ", " + q
                    else:
                        out.append(q)
                    i += m.end()
                    if i < len(pat) and pat[i] == "?":
                        i += 1
            elif c == "|":
                out.append("ya")
                i += 1
            else:
                # chipke akshar ek shabd ki tarah rakho
                j = i
                while j < len(pat) and pat[j] not in \
                        "\\[](){}+*?|^$.":
                    j += 1
                if j == i:
                    out.append(c)
                    i += 1
                else:
                    # aakhri akshar par quantifier lage to use
                    # alag rakho: colou?r -> colo, u ho ya na ho
                    word = pat[i:j]
                    if (j < len(pat) and pat[j] in "+*?{"
                            and len(word) > 1):
                        out.append(word[:-1])
                        out.append(word[-1])
                    else:
                        out.append(word)
                    i = j
        return ", ".join(p for p in out if p)

    _regex_strong = re.compile(
        r"\\[dDwWsSbB.]|\^\S+\$|\[[^\]]+\][+*?{]|\.\*"
        r"|\[[A-Za-z0-9]-[A-Za-z0-9]\]")

    def _regex_token_repl(match):
        tok = match.group(0)
        # chipki viram-chinh aakhir se hata kar wapas lagao
        trail = ""
        while tok and tok[-1] in ",;:)" and \
                tok.count("(") < tok.count(")"):
            trail = tok[-1] + trail
            tok = tok[:-1]
        if tok.endswith((".", ",")) and not tok.endswith(".*"):
            trail = tok[-1] + trail
            tok = tok[:-1]
        if not _regex_strong.search(tok):
            return match.group(0)
        return _regex_words(tok) + trail

    # re.match(r'...') / pattern = r'...' ke andar wala
    # pattern pehle shabdon mein, taaki raw string wala
    # niyam use "raw string power backslash" na banaye.
    def _regex_raw_repl(match):
        inner = match.group(2)
        if not _regex_strong.search(inner):
            return match.group(0)
        return "regex pattern, " + _regex_words(inner)

    # URL/host:port sabse pehle shabdon mein: baad wale niyam
    # query ke & ko "bitwise and" (url = 'https://...?q=x&lang=hi'
    # mein), IP:port ke : ko "anupaat" aur /admin ko "by admin"
    # bana dete the, localhost:3000 ka colon chupchaap gayab
    # hota tha. Sirf pakka roop: scheme wala URL, ya
    # localhost/IP/domain ke saath :port. Aam ratio 3:2, samay
    # 12:30, chapter 3: aur bina port wala localhost nahi
    # phanste; email purane niyam par hi rehta hai.
    def _url_words(match):
        token = match.group(0)
        trail = ""
        while token and token[-1] in ".,;:!?)]":
            trail = token[-1] + trail
            token = token[:-1]
        token = re.sub(r"^https?://", "", token, flags=re.I)
        token = re.sub(r":(\d{2,5})(?=/|$|[?#])",
                       r" port \1 ", token)
        token = token.replace("?", " question mark ")
        token = token.replace("&", " and ")
        token = token.replace("=", " barabar ")
        token = token.replace("+", " plus ")
        token = token.replace("#", " hash ")
        token = token.replace("%", " percent ")
        token = token.replace("~", " tilde ")
        token = token.replace("-", " dash ")
        token = token.replace("_", " underscore ")
        token = token.replace(".", " dot ")
        token = token.replace("/", " slash ")
        token = re.sub(r"\s+", " ", token).strip()
        return token + trail
    text = re.sub(r"https?://[^\s'\"<>()\[\]{}]+",
                  _url_words, text, flags=re.I)
    text = re.sub(
        r"(?<![\w@.-])(?:localhost|(?:\d{1,3}\.){3}\d{1,3}|"
        r"(?:[A-Za-z0-9-]+\.)+(?:com|in|org|net|io|dev|app|"
        r"edu|gov|co|me|info|xyz|online|site|tech|ai))"
        r":\d{2,5}(?:/[^\s'\"<>()\[\]{}]*)?",
        _url_words, text, flags=re.I)
    # LaTeX ganit regex niyam se pehle chinh/shabdon mein:
    # \sum "space, um", \beta "shabd ki seema, eta", \Delta
    # "ank ke alawa koi akshar, elta", \sin "space, in"
    # bolta tha kyunki \s/\b/\D regex-strong hain; \cdot,
    # \leq, \text, \left vaise ke vaise bachte the aur
    # $x^2$ "dollars x square dollars" banta tha. Professor
    # ke jawab mein LaTeX aam hai, isliye jaane-maane command
    # pehle badlo. Command se pehle akshar/ank ho to mat
    # pakdo (docs\sum jaisa path), \d/\w regex class aur
    # price $5 se $10 nahi phanste.
    # printf space/apostrophe flag sirf quoted format string
    # ke andar shabdon mein: printf("% d", x) mein space flag
    # gayab hokar "percent d" (saada %d jaisa) bolta tha,
    # "% 5d"/"%+ d"/"%- d"/"% .2f" mein bhi flag gayab ya
    # minus chipka, "%'d" mein apostrophe bachta tha, aur
    # "%5d and % d" mein doosra % modulo ban jata tha.
    # Bina quote wala x % d asal modulo hai, isliye wahan
    # haath nahi; quoted hissa tabhi pakdo jab andar chipka
    # format spec ho, spec shuruaat mein ho, :/=/( ke baad
    # ho, ya quote se pehle printf/scanf/format jaisa naam
    # ho — "100% done"/"50% discount"/"x % d" nahi phanste.
    # Python '% d' % x wala percent-format bhi chhodo, woh
    # neeche argument se badalta hai.
    def _quoted_space_flag(s):
        spec_re = re.compile(
            r"%(?:(\d+)\$)?([-+0# ']*?)"
            r"(\*(?:\d+\$)?|\d*)(?:\.(\*(?:\d+\$)?|\d*))?"
            r"(hh|ll|[hlLztj])?([diouxXeEfFgGcsapn])"
            r"(?![A-Za-z])")

        def _repl(m):
            positional, flags, width, precision, length, \
                kind = m.groups()
            if " " not in flags and "'" not in flags:
                return m.group(0)
            parts = ["percent"]
            if positional:
                parts += [positional, "dollar"]
            for flag in flags:
                word = {"-": "minus", "+": "plus",
                        "0": "zero", "#": "hash",
                        " ": "space",
                        "'": "apostrophe"}[flag]
                if not parts or parts[-1] != word:
                    parts.append(word)
            if width and width.startswith("*"):
                parts.append("star")
                if width[1:]:
                    parts += [width[1:-1], "dollar"]
            elif width:
                parts.append(width)
            if precision is not None:
                parts.append("dot")
                if precision.startswith("*"):
                    parts.append("star")
                    if precision[1:]:
                        parts += [precision[1:-1], "dollar"]
                elif precision:
                    parts.append(precision)
            if length:
                parts += list(length)
            parts.append(kind)
            return " ".join(parts) + " "

        def _seg(m):
            quote, inner = m.group(1), m.group(2)
            if not any(" " in g[1] or "'" in g[1]
                       for g in spec_re.findall(inner)):
                return m.group(0)
            chipka = re.search(
                r"%[-+0#]*\d*(?:\.\d+)?(?:hh|ll|[hlLztj])?"
                r"[diouxXeEfFgGcsapn%](?![A-Za-z])", inner)
            before = s[max(0, m.start() - 40):m.start()]
            if not (chipka or inner.lstrip().startswith("%")
                    or re.search(r"[:=(\[,]\s*%[-+0# ']*[ ']",
                                 inner)
                    or re.search(r"\b(?:printf|scanf|sprintf|"
                                 r"fprintf|snprintf|format)\b",
                                 before)):
                return m.group(0)
            return quote + spec_re.sub(_repl, inner) + quote

        return re.sub(r"(['\"`])((?:(?!\1).){0,200}?)\1"
                      r"(?!\s*%)", _seg, s)
    text = _quoted_space_flag(text)
    # printf/scanf ke jatil format spec dollar-math/regex se pehle:
    # "%.*f" mein .* ko regex samajh kar "koi bhi ek akshar,
    # zero ya zyada baar" ban jata tha, "%*d" ka star gayab,
    # "%2$s" mein $ ke baad modulo aur scanf "%[^\n]" mein
    # bracket/power bigadta tha. Sirf jatil roop (positional
    # n$, star width/precision, scanset) yahan shabdon mein;
    # saada %d/%s neeche wale format niyam par hi rahega.
    def _complex_format_repl(match):
        positional, flags, width, precision, length, kind, \
            scan_star, scan_body = match.groups()
        parts = ["percent"]
        if scan_body is not None:
            if scan_star:
                parts.append("star")
            parts.append("bracket")
            body = scan_body
            if body.startswith("^"):
                parts.append("caret")
                body = body[1:]
            body = body.replace("\\", " backslash ")
            body = body.replace(",", " comma ")
            body = body.replace("-", " dash ")
            parts.append(re.sub(r"\s+", " ", body).strip())
            return " ".join(p for p in parts if p) + " "
        if positional:
            parts += [positional, "dollar"]
        for flag in flags or "":
            parts.append({"-": "minus", "+": "plus",
                          "0": "zero", "#": "hash"}[flag])
        if width and width.startswith("*"):
            parts.append("star")
            if width[1:]:
                parts += [width[1:-1], "dollar"]
        elif width:
            parts.append(width)
        if precision is not None:
            parts.append("dot")
            if precision.startswith("*"):
                parts.append("star")
                if precision[1:]:
                    parts += [precision[1:-1], "dollar"]
            else:
                parts.append(precision)
        if length:
            parts += list(length)
        parts.append(kind)
        return " ".join(parts) + " "
    text = re.sub(
        r"(?<![\w\)\]])%(?:(\d+)\$)?([-+0#]*)"
        r"(\*(?:\d+\$)?|\d*)(?:\.(\*(?:\d+\$)?|\d*))?"
        r"(hh|ll|[hlLztj])?([diouxXeEfFgGcsapn])"
        r"(?![A-Za-z])"
        r"|(?<![\w\)\]])%(\*)?\[(\^?[^\]\s]{1,30})\]",
        lambda m: _complex_format_repl(m)
        if (m.group(8) is not None or m.group(1)
            or (m.group(3) or "").startswith("*")
            or (m.group(4) or "").startswith("*"))
        else m.group(0), text)
    text = re.sub(r"\$\$(.{1,300}?)\$\$", r" \1 ", text,
                  flags=re.S)
    # Saada $...$ ganit bhi: $x$, $a + b$, $f(x)$, $2x + 3$,
    # $theta$, $sin x$, $1/2$ "dollars x dollars" bolte the
    # kyunki sirf \\ ^ _ = wala andar unwrap hota tha. Price
    # jodi $5 aur $10 / $10-$20 / $5, $10 nahi phansni
    # chahiye: andar prose shabd (3+ akshar, ganit naam
    # chhod kar), aakhir mein operator/comma, ya akela
    # poornank ho to dollars wala roop hi rakho. Ek akela
    # shabd ($name$) variable hai, price nahi. \(...\) bhi
    # LaTeX hai — "(x )" bracket bachta tha, use bhi kholo;
    # C:\(folder) jaisa path colon ki wajah se nahi phansta.
    _math_words = {
        "sin", "cos", "tan", "sec", "csc", "cot", "log", "ln",
        "exp", "lim", "min", "max", "det", "gcd", "lcm",
        "alpha", "beta", "gamma", "delta", "theta", "lambda",
        "mu", "pi", "sigma", "phi", "omega", "rho", "tau",
        "epsilon", "zeta", "eta", "kappa", "nu", "xi", "psi",
        "chi"}
    def _dollar_math(match):
        inner = match.group(1)
        if re.search(r"[\\^_=]", inner):
            return " " + inner + " "
        s = inner.strip()
        if not s or len(s) > 60:
            return match.group(0)
        if re.fullmatch(r"[A-Za-z]+", s):
            return " " + s + " "
        if re.fullmatch(r"\d+", s):
            return match.group(0)
        if not re.fullmatch(r"[A-Za-z0-9\s+\-*/()<>,.!'%|]+", s):
            return match.group(0)
        if s[-1] in "+-*/<>,(":
            return match.group(0)
        if not re.search(r"[A-Za-z+\-*/<>!%|]|\d\.\d", s):
            return match.group(0)
        # Sirf shabdon wala $...$ (\text jaisa) bhi kholo:
        # $hello world$, $x and y$, $force is mass times
        # acceleration$ "dollars ... dollars" bolte the.
        # Price jodi nahi phansni chahiye: band $ ke turant
        # baad ank ho ($5 and $10 mein dusra $ rakam kholta
        # hai), andar ank-shabd/mudra/per ho ($five and
        # $ten, $per kg and $per litre), ya shell variable
        # naam ho ($HOME and $USER) to dollars hi rakho.
        if re.fullmatch(r"[A-Za-z]+(?:[-'][A-Za-z]+)?"
                        r"(?: [A-Za-z]+(?:[-'][A-Za-z]+)?)+", s):
            _next = match.string[match.end():match.end() + 1]
            _block = {
                "zero", "one", "two", "three", "four", "five",
                "six", "seven", "eight", "nine", "ten",
                "eleven", "twelve", "thirteen", "fourteen",
                "fifteen", "sixteen", "seventeen", "eighteen",
                "nineteen", "twenty", "thirty", "forty",
                "fifty", "sixty", "seventy", "eighty",
                "ninety", "hundred", "thousand", "lakh",
                "crore", "million", "billion", "dollar",
                "dollars", "rupee", "rupees", "euro", "euros",
                "pound", "pounds", "yen", "per", "home",
                "user", "path", "pwd", "shell", "term",
                "lang", "hostname", "editor", "display",
                "appdata", "systemroot", "username",
                "computername"}
            if _next.isdigit() or any(
                    _w.lower() in _block
                    for _w in re.findall(r"[A-Za-z]+", s)):
                return match.group(0)
            return " " + s + " "
        for _w in re.findall(r"[A-Za-z]+", s):
            if len(_w) >= 3 and _w.lower() not in _math_words:
                return match.group(0)
        if re.match(r"\d+(?:\.\d+)?\s+[A-Za-z]", s):
            return match.group(0)
        return " " + s + " "
    text = re.sub(r"\$([^$\n]{1,120}?)\$", _dollar_math, text)
    text = re.sub(r"(?<![A-Za-z0-9:])(?<!regex )(?<!pattern )"
                  r"\\\(([^()\n]{1,120}?)\\\)", r" \1 ", text)
    for _ in range(2):
        text = re.sub(
            r"(?<![A-Za-z0-9])\\sqrt\[3\]\{([^{}]{1,60})\}",
            r"∛(\1)", text)
        text = re.sub(
            r"(?<![A-Za-z0-9])\\sqrt\[4\]\{([^{}]{1,60})\}",
            r"∜(\1)", text)
        text = re.sub(
            r"(?<![A-Za-z0-9])\\sqrt\{([^{}]{1,60})\}",
            r"√(\1)", text)
        text = re.sub(
            r"(?<![A-Za-z0-9])\\[dt]?frac\{([^{}]{1,60})\}"
            r"\{([^{}]{1,60})\}", r" \1 / \2 ", text)
        text = re.sub(
            r"(?<![A-Za-z0-9])\\[dt]?binom\{([^{}]{1,40})\}"
            r"\{([^{}]{1,40})\}", r" \1 choose \2 ", text)
    text = re.sub(r"(?<![A-Za-z0-9])\\sqrt\s*([0-9A-Za-z])",
                  r"√\1", text)
    # Index wala root: \sqrt[n]{x} "space, qrt, n mein se koi
    # ek" aur √[3]{27} "square root, 3 mein se koi ek, kul 27
    # baar" bolta tha (bracket regex-class aur brace set ban
    # jata tha); ³√27 "cube square root 27", ⁴√16 "power 4
    # square root 16", ⁿ√x mein ⁿ vaise ka vaisa bachta tha.
    # \sqrt[3]/[4] upar ∛/∜ ban chuke hain. Plain 3√27
    # coefficient (3 guna √27) bhi ho sakta hai, use mat
    # chhedo — sirf superscript/bracket index pakdo.
    def _root_prefix(idx):
        names = {"2": "square", "3": "cube", "4": "fourth",
                 "5": "fifth", "6": "sixth", "7": "seventh",
                 "8": "eighth", "9": "ninth", "10": "tenth"}
        if idx in names:
            return names[idx]
        if idx.isdigit():
            return _ordinal_word(int(idx))
        return idx + "-th"
    def _root_words(idx, inner):
        inner = inner.strip()
        return " %s root of %s%s " % (
            _root_prefix(idx), inner,
            " poora" if re.search(r"[-+*/^]", inner) else "")
    text = re.sub(
        r"(?<![A-Za-z0-9])\\sqrt\[([0-9]+|[A-Za-z])\]"
        r"\{([^{}]{1,60})\}",
        lambda m: _root_words(m.group(1), m.group(2)), text)
    text = re.sub(
        r"√\[([0-9]+|[A-Za-z])\]\{([^{}]{1,60})\}",
        lambda m: _root_words(m.group(1), m.group(2)), text)
    text = re.sub(
        r"√\[([0-9]+|[A-Za-z])\]\(([^()]{1,60})\)",
        lambda m: _root_words(m.group(1), m.group(2)), text)
    text = re.sub(
        r"√\[([0-9]+|[A-Za-z])\]\s*"
        r"([0-9]+(?:\.[0-9]+)?|[A-Za-z]\b)",
        lambda m: _root_words(m.group(1), m.group(2)), text)
    # Plain sqrt[3](x)/sqrt[n](x)/sqrt[3]x "sqrt index 3 phir
    # call of x" bolta tha, jabki \sqrt[3]{x} aur √[3](x)
    # sahi the. Bina backslash wala index root bhi wahi
    # shabdon mein bolo; akela sqrt[3] (indexing jaisa) aur
    # aam sqrt(x)/sqrt16 nahi phanste.
    text = re.sub(
        r"\bsqrt\[([0-9]+|[A-Za-z])\]\{([^{}]{1,60})\}",
        lambda m: _root_words(m.group(1), m.group(2)), text,
        flags=re.I)
    text = re.sub(
        r"\bsqrt\[([0-9]+|[A-Za-z])\]\(([^()]{1,60})\)",
        lambda m: _root_words(m.group(1), m.group(2)), text,
        flags=re.I)
    text = re.sub(
        r"\bsqrt\[([0-9]+|[A-Za-z])\]\s*"
        r"([0-9]+(?:\.[0-9]+)?|[A-Za-z]\b)",
        lambda m: _root_words(m.group(1), m.group(2)), text,
        flags=re.I)
    _sup_idx = {"²": "2", "³": "3", "⁴": "4", "⁵": "5",
                "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9",
                "ⁿ": "n", "ᵏ": "k"}
    text = re.sub(
        r"([²³⁴⁵⁶⁷⁸⁹ⁿᵏ])√\s*(?:\(([^()]{1,60})\)|"
        r"([0-9]+(?:\.[0-9]+)?|[A-Za-z]\b))",
        lambda m: _root_words(_sup_idx[m.group(1)],
                              m.group(2) or m.group(3)), text)
    # Asymptotic notation: Ω(n) "omega (n)", Θ(n log n)
    # "theta (n log n)", o(n) sirf "o of n" bolta tha aur
    # nested O(g(n))/Ω(g(n)) mein band bracket bach jata
    # tha. Balanced scan karke big Omega/big Theta/little
    # omega/little o/big O of bolo. Chhota ω/omega/theta/o
    # sirf complexity-jaisa arg (n/log/^/1/x) ho tabhi
    # asymptotic hai — ω(t) angular velocity function
    # "omega of t" hi rahe, θ(x)/φ(x) bhi "theta/phi of x"
    # (pehle bracket bach jata tha). Bina bracket wala
    # Ω resistance/ohm wala roop nahi phansta.
    def _asymp_words(text):
        labels = {"Ω": "big Omega", "Θ": "big Theta",
                  "O": "big O", "Omega": "big Omega",
                  "Theta": "big Theta"}
        small = {"ω": "little omega", "omega": "little omega",
                 "theta": "big Theta", "o": "little o"}
        greek = {"ω": "omega", "θ": "theta", "φ": "phi",
                 "ψ": "psi", "λ": "lambda", "μ": "mu"}
        out, i = [], 0
        pat = re.compile(
            r"(Ω|Θ|ω|θ|φ|ψ|λ|μ|Omega|Theta|theta|omega|O|o)"
            r"(\s?)\(")
        while i < len(text):
            m = pat.match(text, i)
            if m and i > 0 and (text[i - 1].isalnum()
                                or text[i - 1] == "_"):
                m = None
            if m:
                tok = m.group(1)
                # Shabd/akshar wala roop chipka bracket par
                # hi pakdo, chinh par ek space chalega.
                if tok.isascii() and m.group(2):
                    m = None
            if m:
                open_at = m.end() - 1
                depth, close_at = 0, -1
                for j in range(open_at,
                               min(len(text), open_at + 120)):
                    if text[j] == "(":
                        depth += 1
                    elif text[j] == ")":
                        depth -= 1
                        if depth == 0:
                            close_at = j
                            break
                if close_at > open_at:
                    inner = text[open_at + 1:close_at].strip()
                    if inner and len(inner) <= 60:
                        complex_arg = bool(
                            re.search(r"\bn\b|\blog\b|\^", inner)
                            or inner in ("1", "x"))
                        if tok in labels:
                            label = labels[tok]
                        elif tok in small and complex_arg:
                            label = small[tok]
                        elif tok in greek:
                            label = greek[tok]
                        elif tok in ("theta", "omega"):
                            label = tok
                        else:
                            label = None
                        if label:
                            out.append(" %s of %s " % (label, inner))
                            i = close_at + 1
                            continue
            out.append(text[i]); i += 1
        return "".join(out)
    text = _asymp_words(text)
    text = re.sub(
        r"(?<![A-Za-z0-9])\\(?:text|textbf|textit|mathrm|"
        r"mathbf|mathit|operatorname|mbox)\{([^{}]{1,60})\}",
        r" \1 ", text)
    text = re.sub(r"(?<![A-Za-z0-9])\\vec\{([^{}]{1,20})\}",
                  r" vector \1 ", text)
    text = re.sub(r"(?<![A-Za-z0-9])\\vec\s*([A-Za-z])",
                  r" vector \1 ", text)
    for _cmd, _word in (("hat", "hat"), ("bar", "bar"),
                        ("tilde", "tilde"), ("dot", "dot"),
                        ("ddot", "double dot"),
                        ("overline", "bar"),
                        ("underline", "underline")):
        text = re.sub(
            r"(?<![A-Za-z0-9])\\" + _cmd +
            r"\{([^{}]{1,20})\}",
            r" \1 " + _word + " ", text)
        text = re.sub(
            r"(?<![A-Za-z0-9])\\" + _cmd + r"\s*([A-Za-z])",
            r" \1 " + _word + " ", text)
    text = re.sub(r"(?<![A-Za-z0-9])\\(?:left|right)\s*"
                  r"([()\[\]|])", r"\1", text)
    text = re.sub(r"(?<![A-Za-z0-9])\\(?:left|right)\s*\\"
                  r"([{}])", r"\1", text)
    text = re.sub(r"(?<![A-Za-z0-9])\\(?:left|right)\s*\.",
                  " ", text)
    text = re.sub(r"(?<![A-Za-z0-9])\\(?:begin|end)\{"
                  r"[A-Za-z*]{1,20}\}", " ", text)
    _latex_sym = {
        "alpha": "α", "beta": "β", "gamma": "γ",
        "delta": "δ", "epsilon": "ε", "varepsilon": "ε",
        "zeta": "ζ", "eta": "η", "theta": "θ",
        "vartheta": "θ", "iota": "ι", "kappa": "κ",
        "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ",
        "pi": "π", "rho": "ρ", "sigma": "σ", "tau": "τ",
        "upsilon": "υ", "phi": "φ", "varphi": "φ",
        "chi": "χ", "psi": "ψ", "omega": "ω",
        "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ",
        "Lambda": "Λ", "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ",
        "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
        "int": "∫", "iint": "∫∫", "iiint": "∭",
        "oint": "∮", "sum": "∑", "prod": "∏",
        "partial": "∂", "nabla": "∇", "infty": "∞",
        "cdot": "·", "times": "×", "div": "÷", "pm": "±",
        "mp": "∓", "leq": "≤", "le": "≤", "geq": "≥",
        "ge": "≥", "neq": "≠", "ne": "≠", "approx": "≈",
        "equiv": "≡", "propto": "∝", "sim": "∼",
        "cong": "≅", "perp": "⊥", "parallel": "∥",
        "angle": "∠", "triangle": "△", "in": "∈",
        "notin": "∉", "subset": "⊂", "subseteq": "⊆",
        "supset": "⊃", "supseteq": "⊇", "cup": "∪",
        "cap": "∩", "emptyset": "∅", "varnothing": "∅",
        "bigcup": "⋃", "bigcap": "⋂", "bigvee": "⋁",
        "bigwedge": "⋀", "coprod": "∐", "bigoplus": "⨁",
        "bigotimes": "⨂",
        "forall": "∀", "exists": "∃", "neg": "¬",
        "land": "∧", "lor": "∨", "to": "→",
        "rightarrow": "→", "leftarrow": "←",
        "Rightarrow": "⇒", "Leftarrow": "⇐",
        "Leftrightarrow": "⇔", "leftrightarrow": "↔",
        "mapsto": "↦", "implies": "⇒",
        "ldots": " aur aage ", "cdots": " aur aage ",
        "dots": " aur aage ",
        "quad": " ", "qquad": " ", "displaystyle": " ",
        "textstyle": " ", "limits": " ", "nolimits": " ",
        "hline": " ",
        "sin": " sin ", "cos": " cos ", "tan": " tan ",
        "sec": " sec ", "csc": " csc ", "cot": " cot ",
        "arcsin": " arcsin ", "arccos": " arccos ",
        "arctan": " arctan ", "sinh": " sinh ",
        "cosh": " cosh ", "tanh": " tanh ",
        "log": " log ", "ln": " ln ", "exp": " exp ",
        "lim": " lim ", "min": " min ", "max": " max ",
        "sup": " sup ", "inf": " inf ", "det": " det ",
        "gcd": " gcd ", "lcm": " lcm ", "deg": " deg ",
        "arg": " arg ",
    }
    text = re.sub(
        r"(?<![A-Za-z0-9])\\(" +
        "|".join(sorted(_latex_sym, key=len, reverse=True)) +
        r")(?![A-Za-z])",
        lambda m: _latex_sym[m.group(1)], text)
    text = re.sub(r"\\[,;:!]", " ", text)
    # Function mapping f: R → R mein colon kabhi comma banta
    # tha, kabhi vaise ka vaisa bachta tha (R^2/R+/ℝ wale
    # roop mein), aur "R se R" mein "tak" gayab tha. Sirf
    # ek-akshar naam + set-akshar (power/plus samet) domain
    # aur codomain ho tabhi "f, R se R tak" bolo; note:/time:/
    # Chapter 5: aur f: x → y (chhota akshar) nahi phanste.
    _set_tok = (r"(?:ℝ|ℤ|ℚ|ℕ|ℂ|[A-Z])"
                r"(?:\^\{?[A-Za-z0-9]+\}?|\+)?")
    # Interval domain/codomain bhi: f: [0, 1] → R mein colon
    # bachta tha aur bracket gayab, f: (a, b) → R "type tuple"
    # banta tha, f: R → [0, ∞) mein "tends to" aa jata tha.
    # Interval ko yahin shabdon mein bolo taaki baad wale
    # interval/list niyam use na bigaadein; aam [0, 1] list,
    # point (2, 3) aur x ∈ [0, 1] nahi phanste (mapping
    # wala colon + teer dono chahiye).
    _end_tok = r"(?:-?∞|-?\d+(?:\.\d+)?|[A-Za-z])"
    _int_tok = (r"[\[(]\s*" + _end_tok + r"\s*,\s*"
                + _end_tok + r"\s*[\])]")
    def _mapping_words(match):
        def side(tok):
            m = re.fullmatch(
                r"([\[(])\s*(.+?)\s*,\s*(.+?)\s*([\])])",
                tok)
            if not m:
                return tok, False
            lo = m.group(2).replace("∞", "infinity")
            hi = m.group(3).replace("∞", "infinity")
            kind = {("[", "]"): "band",
                    ("(", ")"): "khula",
                    ("[", ")"): "left band right khula",
                    ("(", "]"): "left khula right band"}[
                        (m.group(1), m.group(4))]
            return (lo + " se " + hi + " tak " + kind
                    + " interval"), True
        dom, _ = side(match.group(2))
        cod, cod_int = side(match.group(3))
        tail = "" if cod_int else " tak"
        return match.group(1) + ", " + dom + " se " + cod + tail
    text = re.sub(
        r"\b([A-Za-z])\s*:\s*(" + _set_tok + r"|"
        + _int_tok + r")\s*(?:->|→)\s*(" + _set_tok
        + r"|" + _int_tok + r")(?![\w^+\])])",
        _mapping_words, text)
    # Double/triple integral aur differential: ∫∫ "integral
    # integral", ∭ vaise ka vaisa aur ∮ F · dr mein dr
    # "Doctor" bolta tha. Integral wali line mein hi dx/dr
    # ko "d x"/"d r" bolo; dy/dx aur aam shabd nahi phanste.
    text = text.replace("∫∫∫", " triple integral ")
    text = text.replace("∫∫", " double integral ")
    text = text.replace("∭", " triple integral ")
    # Bounds wala int_a^b ... dx bhi integral line hai: usmein
    # "integral" shabd us samay hota hi nahi, isliye dx chipka
    # bachta tha jabki integral_a^b ... dx "d x" bolta tha.
    def _diff_line(line):
        if not re.search(r"[∫∮]|integral|\bint\s*_", line):
            return line
        line = re.sub(r"\bd([xyztrsuvVAS])(?![A-Za-z])",
                      r"d \1", line)
        line = re.sub(r"\bd([θφ])", r"d \1", line)
        return line
    text = "\n".join(_diff_line(ln) for ln in text.split("\n"))
    # Ganit wala .../… "aur aage": 1 + 2 + ... + n mein
    # khaali pause aur 1, 2, 3, … mein sirf "." bachta tha.
    # Prose "Wait..." nahi phansta (peeche akshar hai).
    text = re.sub(r"(?<=[0-9+,])\s*(?:\.\.\.|…)\s*"
                  r"(?=[+,0-9A-Za-z]|$)", " aur aage ", text)
    # Prose ellipsis vaise ka vaisa bachta tha: Wait...
    # phir, socho... phir, etc... sab lao (etc. niyam pehla
    # dot kha kar "vagera.." chhod deta tha). Shabd se chipka
    # ... rukne ka comma hai, vaakya-ant par poora viram;
    # a ... b jaise ek-akshar jode mein "aur aage" hai.
    # print( ... ) / x = ... code ellipsis nahi phansta
    # (peeche akshar/ank nahi hai).
    text = re.sub(r"\betc\.\.\.(?=\s*$)", "vagera.",
                  text, flags=re.I | re.M)
    text = re.sub(r"\betc\.\.\.", "vagera,", text,
                  flags=re.I)
    text = re.sub(r"([A-Za-z])\.\.\.(?=\s*$)", r"\1.",
                  text, flags=re.M)
    text = re.sub(r"([A-Za-z])\.\.\.(?=\s)", r"\1,", text)
    text = re.sub(r"(?<=\b[A-Za-z0-9])\s+\.\.\.\s+"
                  r"(?=[A-Za-z0-9]\b)", " aur aage ", text)
    # Range wala .. vaise ka vaisa bachta tha: 1..10,
    # arr[0..5], x in 1..n, 'a'..'z', 1..=10 (samet),
    # 0..<10 (aakhri shaamil nahi), arr[..5]/arr[2..]/
    # arr[..] slice. Sirf pakka range roop pakdo — ank,
    # akela akshar, quote wala akshar ya Q1 jaisa chhota
    # naam dono ore, ya code sandarbh (in/=/bracket) mein
    # bada naam; ..= aur ..< khud code chinh hain isliye
    # unpar bada naam bhi chalega. Path ../folder, cd ..,
    # path/to/../file, prose Delhi..Mumbai / Wait.. phir
    # aur Wait... nahi phanste.
    _range_atom = (r"(?:-?\d+(?:\.\d+)?|['\"][A-Za-z]['\"]"
                   r"|[A-Za-z]\d*|[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)")
    _range_name = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"
    def _range_clean(tok):
        return tok.strip().strip("'\"")
    def _range_repl(suffix):
        def repl(m):
            return (_range_clean(m.group(1)) + " se "
                    + _range_clean(m.group(2)) + suffix)
        return repl
    text = re.sub(r"\[\s*\.\.\s*\]",
                  "[poora range]", text)
    text = re.sub(r"\[\s*\.\.\s*(" + _range_atom + r")\s*\]",
                  lambda m: "[shuru se "
                  + _range_clean(m.group(1)) + " tak]", text)
    text = re.sub(r"\[\s*(" + _range_atom + r")\s*\.\.\s*\]",
                  lambda m: "[" + _range_clean(m.group(1))
                  + " se aakhir tak]", text)
    text = re.sub(r"(?<![\w.])(" + _range_name + r"|-?\d+(?:\.\d+)?"
                  r"|['\"][A-Za-z]['\"])\s*\.\.=\s*("
                  + _range_name + r"|-?\d+(?:\.\d+)?"
                  r"|['\"][A-Za-z]['\"])(?![\w])",
                  _range_repl(" tak samet"), text)
    text = re.sub(r"(?<![\w.])(" + _range_name + r"|-?\d+(?:\.\d+)?"
                  r"|['\"][A-Za-z]['\"])\s*\.\.<\s*("
                  + _range_name + r"|-?\d+(?:\.\d+)?"
                  r"|['\"][A-Za-z]['\"])(?![\w])",
                  lambda m: (_range_clean(m.group(1)) + " se "
                             + _range_clean(m.group(2))
                             + " tak, aakhri shaamil nahi"), text)
    text = re.sub(r"(?<![\w.])(" + _range_atom + r")\s*\.\.\s*("
                  + _range_atom + r")(?![\w])",
                  _range_repl(" tak"), text)
    text = re.sub(
        r"(\b(?:in|range|case)\s+|[\[({=,;:]\s*)("
        + _range_name + r")\s*\.\.\s*(" + _range_name
        + r")(?![\w])",
        lambda m: (m.group(1) + m.group(2) + " se "
                   + m.group(3) + " tak"), text)
    text = text.replace("î", " i hat ").replace("ĵ", " j hat ")
    # Windows/UNC/relative backslash path regex niyam se pehle
    # shabdon mein: C:\Users\anpur\Desktop\notes.pdf mein \D
    # ko regex "ank ke alawa" aur \n ko "nayi line" samajh
    # kar poora path tod deta tha ("C:, U, sers, a, npur..."),
    # \\server\share aur .\src\main.py bhi bigadte the, jabki
    # aakhir wala path niyam sahi bolta tha — bas wahan tak
    # path bachta hi nahi tha. Sirf pakka path roop pakdo:
    # drive akshar + :\ ya :/, UNC \\server\share, ./ ../ ~/
    # wala, do ya zyada backslash wala relative, ya extension
    # par khatm hone wala relative (src\main.py,
    # src/components/Header.jsx). hello\nworld (ek backslash,
    # extension nahi), regex \d+/\w+, LaTeX \alpha + \beta,
    # ratio/samay aur a/b bhaag nahi phanste; segment LaTeX
    # command ho to relative roop chhod do.
    _seg = r"[\w.\-()]+(?: +[\w.\-()]+(?=[\\/]))*"
    def _win_path_words(match):
        token = match.group(0)
        trail = ""
        while token and token[-1] in ".,;:!?":
            trail = token[-1] + trail
            token = token[:-1]
        if not token:
            return match.group(0)
        token = re.sub(r"^([A-Za-z]):([\\/])",
                       lambda m: m.group(1) + " drive "
                       + ("backslash " if m.group(2) == "\\"
                          else "slash "), token)
        token = token.replace("\\\\", "double backslash ")
        token = token.replace("\\", " backslash ")
        token = token.replace("/", " slash ")
        token = token.replace(".", " dot ")
        token = token.replace("~", "home")
        return re.sub(r"\s+", " ", token).strip() + trail
    # Quote ke andar wala path vaise ka vaisa bachta tha;
    # shabdon mein badal kar double-quote mein rakho taaki
    # open('C:\data\input.csv') "open of C drive..." bane
    # aur r'C:\notes' raw-string niyam se sahi bole.
    def _quoted_path_words(match):
        class _M:
            def group(self, _n=0):
                return match.group(2)
        return '"' + _win_path_words(_M()) + '"'
    for _core in (
            r"\\\\" + _seg + r"(?:\\" + _seg + r")+",
            r"[A-Za-z]:[\\/]" + _seg
            + r"(?:[\\/]" + _seg + r")*",
            r"(?:\.\.?|~)[\\/]" + _seg
            + r"(?:[\\/]" + _seg + r")*"):
        text = re.sub(r"(['\"])(" + _core + r")\1",
                      _quoted_path_words, text)
        text = re.sub(r"(?<![\w\\/.])" + _core,
                      _win_path_words, text)
    def _rel_path_words(match):
        token = match.group(0)
        if any(part in _latex_cmds
               for part in re.split(r"[\\/]", token)):
            return token
        return _win_path_words(match)
    text = re.sub(
        r"(?<![\w\\/.])" + _seg + r"(?:\\" + _seg + r"){2,}",
        _rel_path_words, text)
    text = re.sub(
        r"(?<![\w\\/.])" + _seg + r"(?:[\\/]" + _seg + r")+"
        + r"\.[A-Za-z]{1,8}(?![\w])",
        _rel_path_words, text)
    text = re.sub(r"(?<![\w'\"])r(['\"])((?:(?!\1).){1,120}?)\1",
                  _regex_raw_repl, text, flags=re.I)
    text = re.sub(
        r"\b(?:re\.(?:match|search|fullmatch|findall|finditer"
        r"|sub|split|compile))\s*\(\s*(['\"])"
        r"((?:(?!\1).){1,120}?)\1",
        lambda m: m.group(0).split("(")[0] + "(regex pattern, "
        + _regex_words(m.group(2)), text)
    # bina quote wala pattern: space se alag token jisme
    # pakka regex chinh ho
    text = re.sub(r"(?<!\S)\S*(?:\\[dDwWsSbB.]|\.\*"
                  r"|\[[^\]\s]+\][+*?{])\S*",
                  _regex_token_repl, text)
    text = re.sub(r"(?<!\S)\^\S+\$(?!\S)",
                  _regex_token_repl, text)
    # kamzor roop colou?r / x* sirf regex-sandarbh wali
    # line mein
    def _regex_weak_line(line):
        if not re.search(r"\b(regex|pattern|spelling)\b",
                         line, re.I):
            return line
        return re.sub(r"(?<!\S)[A-Za-z]+[?*](?!\S)|"
                      r"(?<!\S)[A-Za-z]*[A-Za-z][?*][A-Za-z]+"
                      r"(?!\S)",
                      lambda m: _regex_words(m.group(0)), line)
    text = "\n".join(_regex_weak_line(ln)
                     for ln in text.split("\n"))

    text = re.sub(r"@media\s+([^{]+)\{", _css_media_repl,
                  text)
    text = re.sub(r"@supports\s+([^{]+)\{",
                  _css_supports_repl, text)
    text = re.sub(r"@keyframes\s+([\w-]+)\s*\{",
                  r"keyframes \1, ", text)
    text = re.sub(r"([^{}]+)\{([^{}]*)\}", _css_rule_repl,
                  text)
    text = re.sub(
        r"(['\"])((?:\\.|(?!\1)[^\\\n]){0,200}?)\1",
        _quoted_escape_words, text)
    # Dict literal ki single-quote key ke andar ka colon/
    # hyphen: {'a:b': 1} mein b ko bytes-prefix samajh kar
    # "a colon bytes colon 1", {'a-b': 1} "a minus b" aur
    # {'max-size': 5} mein hyphen vaise ka vaisa bachta tha,
    # jabki index key d['a:b']/d['max-size'] sahi bolta hai.
    # Sirf { ya comma ke baad wali key (aage colon pakka)
    # ke quote hata kar andar ka colon/hyphen shabdon mein
    # bolo; value wali string, set {'a', 'b'}, asli
    # b'hello'/{'k': b'hello'} aur prose quote nahi
    # phanste. Comma/bracket wali key chhod do.
    def _dict_key_repl(match):
        key = re.sub(r"(?<=\w)-(?=\w)", " hyphen ",
                     match.group(2))
        key = re.sub(r"\s*:\s*", " colon ", key).strip()
        # Double-quote key rakho taaki aage wala dictionary
        # niyam use pehchane; quote poori tarah hatane se
        # "dictionary ... colon" ki jagah kaccha colon
        # bach jata tha.
        # Band quote se pehle space: "a colon b" mein aakhri
        # b ko bytes-prefix niyam b" samajh leta tha.
        return match.group(1) + '"' + key + ' "' + match.group(3)
    text = re.sub(
        r"([\{,]\s*)'([^'\n,\{\}\[\]()]{1,60})'(\s*:)",
        _dict_key_repl, text)
    # Container (list/tuple/set/call) ke andar colon wali
    # string: ['a:b', 'c'] "list a:bytes ,c" (b bytes-prefix
    # samjha gaya), ('db:host', ...) aur {'a:b', ...} mein
    # colon vaise ka vaisa bachta tha, jabki dict/index key
    # mein "colon" shabd bolta hai. Sirf [({ ya comma ke
    # baad aur comma/band-bracket se pehle wali quoted
    # string ke andar ka chipka colon (akshar ke dono ore,
    # space nahi) shabdon mein bolo. Samay/ratio wala
    # ank:ank (['10:30']) aur prose colon+space
    # ('Error: ...') nahi phanste; akeli x = 'a:b' bhi
    # vaise hi rahi (container sandarbh nahi).
    def _container_colon_repl(match):
        inner = match.group(3)
        if not re.search(r"[A-Za-z]:|:\d*[A-Za-z]", inner):
            return match.group(0)
        inner = re.sub(r"(?<=[\w])\s*:\s*(?=[\w])",
                       " colon ", inner).strip()
        # Dict key ki tarah double-quote + band quote se
        # pehle space, taaki aakhri b/r/f prefix na bane
        # aur aage wale list/tuple niyam string pehchanen.
        return match.group(1) + '"' + inner + ' "'
    # Suffix lookahead mein rakho: comma kha lene se agli
    # string ka peeche wala comma gayab ho jata tha aur
    # ['a:b', 'x:y'] mein dusri string nahi pakdi jati thi.
    text = re.sub(
        r"([\[\(\{,]\s*)(['\"])"
        r"([^'\"\n,\{\}\[\]()]{0,60}?[\w]:[\w][^'\"\n,\{\}\[\]()]{0,60}?)"
        r"\2(?=\s*[,\)\]\}])",
        _container_colon_repl, text)
    # Prefix se turant pehle quote ho to woh prefix nahi,
    # quote ke andar ka akshar hai: ["f", "g"] mein f ko
    # f-string aur ["a", "b", "c"] mein b ko bytes samajh
    # kar agle quote tak ka hissa nigal jata tha ("list a,
    # bytes ,c"). Isliye prefix ke peeche shabd-akshar ya
    # quote dono mana hain; asli f"..."/b"..." ke peeche
    # space, bracket, barabar ya comma hota hai.
    # f''(x) / f'''(x) ganit ka double/triple prime hai,
    # khaali f-string nahi: bracket se pehle wala f'' pehle
    # shabdon mein badlo, warna neeche wala f-string niyam
    # use "f-string of x" bana deta tha. Bina bracket wala
    # f'' (x = f'', print(f'')) code wala khaali f-string
    # hi raha, f'Hello {name}' bhi nahi phansta. Ek prime
    # wala f'(x) bhi yahin bachao: vaakya mein dusra prime
    # (g'(x)) ho to f'...g' jodi f-string ban jati thi, aur
    # f''''(x) chaar prime bhi f-string ''(x) bachta tha.
    # Prime shabd ke baad space mat chhodo, warna "double
    # prime (x) is" mein (x) suchi-marker samajh kar
    # "double prime x, is" ban jata tha; chipka bracket
    # aage prime-of niyam se "double prime of x" banta hai.
    _f_prime_words = {"'": "prime", "''": "double prime",
                      "'''": "triple prime",
                      "''''": "four prime"}
    text = re.sub(r"(?<![\w'\"])f(''''|'''|''|')(?=\s*\()",
                  lambda m: "f " + _f_prime_words[m.group(1)],
                  text)
    text = re.sub(r"(?<![\w'\"])f(['\"])"
                  r"((?:(?!\1).){0,120}?)\1",
                  _fstring_repl, text)
    # Prefix wali string vaise ki vaisi bachti thi:
    # b"hello" awaaz mein 'b"hello"', r"C:\Users" mein
    # 'r"C drive backslash Users"', print(b"hello") mein
    # "bhello", b"" mein 'b""' aur r'' mein "r double
    # prime" banta tha; fr/rf f-string bhi nahi pakdi
    # jati thi. Sirf chipka prefix+quote roop pakdo
    # (orb"hi" jaise shabd ke beech wala, club = "sports"
    # aur prose "letter b" nahi phanste); prefix ko uske
    # matlab ke shabdon mein bolo, andar ka hissa vaise
    # hi aage ke niyamon se guzre.
    def _prefix_string_repl(match):
        prefix = match.group(1).lower()
        inner = match.group(3)
        if prefix in ("fr", "rf"):
            return "f-string " + _fstring_inner(inner).strip()
        names = {"b": "bytes", "r": "raw string",
                 "u": "unicode string",
                 "rb": "raw bytes", "br": "raw bytes"}
        if not inner.strip():
            return "empty " + names[prefix]
        return names[prefix] + " " + inner.strip()
    text = re.sub(r"(?<![\w'\"])(rb|br|fr|rf|b|r|u)(['\"])"
                  r"((?:(?!\2).){0,120}?)\2",
                  _prefix_string_repl, text, flags=re.I)
    # Star import aur code wala ellipsis: `from os import *`
    # mein star gayab ho jata tha ("from os import"), aur
    # `x = ...`/`arr[...]`/`def f(): ...`/`return ...`
    # mein ... vaise ka vaisa bachta tha (awaaz mein rukawat
    # ya khaali). Star sirf import ke turant baad pakdo
    # (a * b guna vaise hi); ellipsis sirf code sandarbh
    # mein — peeche =, [, (, comma, colon, return ya line
    # ki shuruaat ho — prose "Wait..."/"Loading... please"
    # aur "matlab ... hota hai" nahi phanste. Ek-hisse wala
    # quoted path route = "/home" "by home" banta tha
    # (do hisse wala "/home/user" pehle se slash bolta hai);
    # sirf quote ke andar shuru wala /shabd pakdo, x = "a/b"
    # aur aam bhaag (10 / 2) nahi phanste.
    text = re.sub(r"\bimport\s+\*(?=\s*(?:\n|$|#))",
                  "import star sab kuch", text)
    text = re.sub(r"(?<![\w'\"])(['\"])/([A-Za-z][\w-]*)\1",
                  r"slash \2", text)
    text = re.sub(r"(?<=[=\[\(,:])\s*\.\.\.(?=\s*(?:[\]\)},:=\n]|$))",
                  " ellipsis", text)
    text = re.sub(r"\breturn\s+\.\.\.(?=\s*(?:\n|$))",
                  "return ellipsis", text)
    text = re.sub(r"(?m)^(\s*)\.\.\.\s*$", r"\1ellipsis", text)
    # Relative import ke dot vaise ke vaise bachte the:
    # `from . import utils` awaaz mein "from . import
    # utils", `from ..models import User` mein "..models"
    # banta tha. Sirf line ke shuru wale from ke turant
    # baad ke dot pakdo aur har dot ko "dot" bolo; aam
    # `import os.path`, `x = a.b.c` aur prose ke dot
    # nahi phanste.
    def _relative_import_repl(match):
        dots = " ".join(["dot"] * len(match.group(2)))
        module = match.group(3) or ""
        if module:
            module = " " + module
        return match.group(1) + dots + module + match.group(4)
    text = re.sub(
        r"(?m)^(\s*from\s+)(\.+)([A-Za-z_][\w.]*)?"
        r"(\s+import\b)",
        _relative_import_repl, text)
    # Line par akela decorator "at" banta tha:
    # @app.route('/home') "at app dot route", @cache(ttl=60)
    # "at cache" aur @login_required "at login required"
    # sunta tha (jaane-pehchane naam wala niyam underscore
    # wale naam aur dot/call wale decorator nahi pakadta
    # tha). Sirf woh line pakdo jo poori ki poori decorator
    # ho — @naam, @obj.method ya @naam(args) akela; prose
    # "@username ne kaha", email aur "meet @ 5" nahi
    # phanste.
    # Naam hi "decorator" ho (@decorator akeli line par) to
    # "decorator decorator" dohra banta tha; tab naam hi kaafi
    # hai, label mat jodo. @decorator(args) mein bhi wahi.
    def _decorator_line_repl(match):
        if re.match(r"decorator(?:\(|$)", match.group(2)):
            return match.group(1) + match.group(2)
        return match.group(1) + "decorator " + match.group(2)
    text = re.sub(
        r"(?m)^(\s*)@([A-Za-z_][\w.]*(?:\([^()\n]{0,90}\))?)\s*$",
        _decorator_line_repl, text)
    # Control-flow wali shart ke bracket vaise ke vaise
    # bachte the: `if (x > 5):` "if (x bada hai 5),",
    # `while (running):`, `elif (score >= 90):`,
    # `for (let i = 0; i < 5; i++) {`, `switch (choice) {`
    # aur `catch (error) {` mein bracket awaaz mein rukawat
    # bante the, jabki Python roop `if x > 5:` saaf bolta
    # hai. Sirf keyword ke turant baad wala bracket hatao
    # jab uske baad colon/brace/as/and/or jaisa code
    # sandarbh ho — prose "if (possible) kal aana",
    # "while (waiting) hum baat karenge" aur "Note
    # (important)" nahi phanste. Andar ek star ka nested
    # bracket chalega (len(items) jaisa); dohra bracket
    # ((x > 5)) ke liye dohrao.
    for _ in range(3):
        text = re.sub(
            r"\b(if|elif|while|for|switch|catch|with|try|"
            r"synchronized|and|or|not)\s*"
            r"\(\s*((?:[^()\n]|\([^()\n]*\))+?)\s*\)"
            r"(?=\s*(?::|\{|as\b|and\b|or\b|&&|\|\||"
            r"==|!=|>=|<=|>|<)|\s*$)",
            r"\1 \2", text, flags=re.M)
    # Upar wala niyam colon/brace par hi rukta tha, isliye
    # bina brace wala C/Java roop while (n > 0) n-- aur
    # for (i = 0; i < 5; i++) print(i) mein bracket vaise
    # ke vaise bachte the. Andar tulna/;/barabar/++/--
    # jaisa code chinh ho aur aage statement wala naam ho
    # tabhi bracket hatao — prose while (waiting) hum...,
    # if (possible) kal... nahi phanste.
    text = re.sub(
        r"\b(while|for|if|elif)\s*"
        r"\(\s*((?:[^()\n]|\([^()\n]*\))+?)\s*\)"
        r"(?=\s+[A-Za-z_]\w*\s*(?:\(|--|\+\+|=|;|$))",
        lambda m: (m.group(1) + " " + m.group(2)
                   if re.search(r"[<>=;]|\+\+|--",
                                m.group(2))
                   else m.group(0)),
        text, flags=re.M)
    # Label shabd ke baad wala bracket-marker comma-list mein
    # function-call ban jata tha: "point (a), point (b)" mein
    # pehla bracket bachta aur baaki "point of b" bolte the,
    # "sub-part (b)"/"sub-section (b)" bhi "of b", "part
    # (a)(i)" dono bracket samet aur "section 5(a)" vaise ka
    # vaisa bachta tha — marker niyam sirf band-bracket ke
    # baad space+shabd par chalta hai. Label shabd (part/
    # section/clause/option/choice/answer/point/step/
    # question/exercise/example/figure/diagram/rule, sub-
    # wala roop samet) ke baad ek akshar/roman/ank wala
    # bracket, uske chipka dusra aisa bracket aur ank ke
    # chipka bracket (section 5(a)) yahin kholo; aage shabd
    # ho to marker jaisa comma lagao. point (2, 3) coordinate
    # (comma andar), f(x)/sin(x)/print(x) call, formula
    # (a+b) aur (hello) nahi phanste.
    def _label_bracket_repl(match):
        word = match.group("word")
        labels = [match.group("lab")]
        if match.group("lab2"):
            labels.append(match.group("lab2"))
        spoken = word + " " + " ".join(labels)
        rest = match.string[match.end():]
        if re.match(r"\s+[A-Za-z]", rest):
            spoken += ","
        return spoken
    text = re.sub(
        r"\b(?P<word>(?:sub[- ]?)?(?:part|section|clause|"
        r"option|choice|answer|point|step|question|exercise|"
        r"example|figure|diagram|rule))\s+"
        r"\(\s*(?P<lab>\d{1,2}|[a-zA-Z]|"
        r"i{1,3}|iv|vi{1,3}|ix)\s*\)"
        r"(?:\s*\(\s*(?P<lab2>\d{1,2}|[a-zA-Z]|"
        r"i{1,3}|iv|vi{1,3}|ix)\s*\))?",
        _label_bracket_repl, text, flags=re.I)
    text = re.sub(
        r"\b(?P<word>section|clause|part|rule)\s+"
        r"(?P<num>\d{1,2})\s*"
        r"\(\s*(?P<lab>[a-zA-Z]|i{1,3}|iv|vi{1,3}|ix)\s*\)",
        lambda m: (m.group("word") + " " + m.group("num") +
                   " " + m.group("lab") +
                   ("," if re.match(
                       r"\s+[A-Za-z]",
                       m.string[m.end():]) else "")),
        text, flags=re.I)
    # Spacing wala code roop bracket/dot samet bachta
    # tha: `result = fetch_data (url)` "fetch data
    # (url)", `obj . method ()` poora vaise ka vaisa,
    # `self . name = name` mein dot, aur
    # `value = await (fetch())` mein bahari bracket.
    # Pehle inhe aam chipke roop mein badal do taaki
    # aage wale call/dot niyam shabdon mein bolen.
    # Sirf asal code sandarbh pakdo: spaced dot ke
    # dono taraf chhote akshar wale naam (vakya wala
    # "Hello . World" nahi phansta); spaced call
    # barabar/return/await/bracket/operator ke baad,
    # ya line-shuru mein underscore/dot/builtin naam
    # ho tabhi — prose "Note (important)", "Hello
    # Professor (sir)", "total (discount ke baad)"
    # (kai shabd wala tark, koi operator/comma nahi)
    # aur "print (hello world)" nahi phanste.
    for _ in range(3):
        text = re.sub(r"\b([a-z_]\w*)\s+\.\s+([a-z_]\w*)\b",
                      r"\1.\2", text)
        text = re.sub(r"\b([a-z_]\w*)\s+\.([a-z_]\w*)\b",
                      r"\1.\2", text)
    text = re.sub(r"\b([a-z_]\w*)\.\s+([a-z_]\w*)\s*\(",
                  r"\1.\2(", text)
    text = re.sub(
        r"\b(await|yield\s+from)\s+\(\s*"
        r"([A-Za-z_][\w.]*\([^()\n]{0,90}\))\s*\)",
        r"\1 \2", text)
    _builtins = {"print", "len", "str", "int", "float",
                 "bool", "list", "dict", "set", "tuple",
                 "type", "range", "input", "open", "sum",
                 "min", "max", "abs", "sorted", "reversed",
                 "enumerate", "zip", "map", "filter",
                 "isinstance", "callable", "hasattr",
                 "getattr", "setattr"}
    def _spaced_call_repl(match):
        context, name, args = (match.group(1), match.group(2),
                               match.group(3))
        strong_name = ("_" in name or "." in name
                       or name in _builtins)
        weak_context = (not context.strip()
                        or context.strip() in
                        ("if", "while", "elif", "and", "or",
                         "not"))
        if weak_context and not strong_name:
            return match.group(0)
        stripped = args.strip()
        if (stripped and " " in stripped
                and not re.search(r"[,=+\-*/%<>!&|'\"\[\]]",
                                  stripped)):
            return match.group(0)
        return context + name + "(" + args + ")"
    text = re.sub(
        r"(?m)(^|[=(:,;+\-*/%]\s*|"
        r"\b(?:return|await|yield|if|while|elif|and|or|not)\s+)"
        r"([a-z_]\w*(?:\.[a-z_]\w*)*)\s+\(([^()\n]{0,90})\)",
        _spaced_call_repl, text)
    # Space wala ganit function bracket suchi-marker ban
    # jata tha: "sin (x) is", "f (x) is", "arcsin (x) is",
    # "sin^-1 (x) is", "P (A) is" sab "sin x, is" bolte
    # the, aur "cos (1/2)"/"g (x+1)"/"h (t) =" mein bracket
    # vaise ka vaisa ya guna banta tha — jabki chipka roop
    # sin(x)/f(x+1)/inverse sin(x) sahi "of" bolta hai.
    # Jaane-maane ganit naam (power/inverse samet), ek-
    # akshar function aur prime ke baad wala space hata
    # kar chipka roop bana do; tark ganit-roop hi ho (ek
    # akshar/ank/Greek naam ya operator wala), taaki
    # "Note (important)", "Hello Professor (sir)",
    # "total (discount ke baad)", "option A (correct)"
    # aur "print (hello world)" na phansein. Label wala
    # point (a)/step (2) upar pehle hi khul chuka hai.
    def _math_spaced_repl(match):
        name = re.sub(r"\s+", "", match.group(1))
        arg = match.group(2).strip()
        words = re.findall(r"[A-Za-z]+", arg)
        greek = {"theta", "alpha", "beta", "gamma",
                 "delta", "phi", "pi", "omega", "lambda",
                 "mu", "sin", "cos", "tan", "log", "ln"}
        if not arg or any(len(w) > 1 and w.lower()
                          not in greek for w in words):
            return match.group(0)
        if not (re.fullmatch(
                r"[A-Za-z]|\d+(?:\.\d+)?", arg)
                or arg.lower() in greek
                or re.search(r"[+\-*/=<>|^°%,]|\d", arg)):
            return match.group(0)
        return name + "(" + arg + ")"
    _math_names = (
        r"arcsinh|arccosh|arctanh|arcsin|arccos|arctan|"
        r"arcsec|arccsc|arccot|asin|acos|atan|sinh|cosh|"
        r"tanh|coth|sech|csch|sin|cos|tan|cot|sec|cosec|"
        r"csc|log|ln|exp|sqrt|inverse|prime")
    _arc_full = {"arcsin": "arc sine",
                 "arccos": "arc cosine",
                 "arctan": "arc tangent",
                 "arcsec": "arc secant",
                 "arccsc": "arc cosecant",
                 "arccot": "arc cotangent",
                 "arcsinh": "arc hyperbolic sine",
                 "arccosh": "arc hyperbolic cosine",
                 "arctanh": "arc hyperbolic tangent"}
    def _arc_repl(match):
        arg = match.group(2).strip()
        words = re.findall(r"[A-Za-z]+", arg)
        greek = {"theta", "alpha", "beta", "gamma",
                 "delta", "phi", "pi", "omega", "lambda",
                 "mu", "sin", "cos", "tan", "log", "ln"}
        if not arg or any(len(w) > 1 and w.lower()
                          not in greek for w in words):
            return match.group(0)
        return (_arc_full[match.group(1).lower()]
                + " of " + arg)
    for _ in range(3):
        # Arc naam ke bhinn tark mein bracket bachta tha:
        # arccos(1/2)/arcsin (1/2) "arccos(1 bata 2)" bolte
        # the, jabki arctan(1)/arcsin(x) sahi the. Poora
        # naam + of seedha yahin bolo, tark aage ke
        # niyamon se shabdon mein badlega.
        text = re.sub(
            r"\b(arcsinh|arccosh|arctanh|arcsin|arccos|"
            r"arctan|arcsec|arccsc|arccot)\s*"
            r"\(([^()\n]{1,40})\)",
            _arc_repl, text, flags=re.I)
        text = re.sub(
            r"\b((?:" + _math_names +
            r")(?:\s*\^\s*-?\d+)?)\s+\(([^()\n]{1,40})\)",
            _math_spaced_repl, text, flags=re.I)
        text = re.sub(
            r"(?<![A-Za-z])([A-Za-z]|[α-ωΑ-Ω])"
            r"\s+\(([^()\n]{1,40})\)",
            _math_spaced_repl, text)
        text = re.sub(r"([A-Za-z])('{1,4})\s+\(",
                      r"\1\2(", text)
    # Chained/indexed call ke bracket vaise ke vaise
    # bachte ya argument gayab ho jata tha: `make()(5)`
    # "make(5)", `f(1)(2)` "f of 1(2)", `funcs[0](5)`
    # "funcs0" (index aur argument dono gayab),
    # `handlers['click'](event)` "handlers'click'"
    # sunta tha. Dusri call ko "phir call" shabdon mein
    # badal do taaki aage wala aam call niyam use
    # "phir call of 5" bole. Sirf asal code roop pakdo:
    # naam(args)( ya naam[index]( — ganit wala
    # (a + b)(c + d), markdown link [text](url) aur
    # prose bracket nahi phanste. Teen wala chain
    # make()()() ke liye dohrao.
    for _ in range(3):
        text = re.sub(
            r"([A-Za-z_][\w.]*\([^()\n]{0,90}\))\(",
            r"\1 phir call(", text)
        text = re.sub(
            r"([A-Za-z_]\w*(?:\[[^\]\n]{0,60}\])+)\(",
            r"\1 phir call(", text)
    # Generic type wala bracket index ban jata tha:
    # `Vector = list[float]` "list index float",
    # `Matrix = list[list[float]]` mein andar wala bhi
    # index, aur naye Python ka `def first[T](items:
    # list[T]) -> T:` poora bigad kar "def firstT se T"
    # banta tha (params gayab), `class Box[T]:` "class
    # Box index T" sunta tha. Sirf type-naam wala andar
    # pakdo (int/str/list/Capital naam/T jaise), isliye
    # arr[0], list[0], matrix[row][col] index vaise hi
    # rahenge. Andar wala pehle, phir bahar wala.
    _type_inner = (r"(?:int|str|float|bool|bytes|bytearray|"
                   r"list|dict|tuple|set|frozenset|complex|"
                   r"object|None|[A-Z]\w*)(?: of [\w, ]+)?"
                   r"(?:\s*,\s*(?:int|str|float|bool|bytes|"
                   r"list|dict|tuple|set|None|[A-Z]\w*)"
                   r"(?: of [\w, ]+)?)*")
    # typing wale naam bhi index ban jate the:
    # `x: Optional[int]` "Optional index int",
    # `Union[int, str]`, `Final[int]`, `Sequence[int]`,
    # `Literal['a', 'b']` mein quote bachte the, aur
    # `Callable[[int, str], bool]` "Callable index list
    # int, str, bool" banta tha. Capital outer naam
    # (Box[int] jaisa custom generic bhi) tabhi pakdo jab
    # andar asal type ho — ek-akshar E[X] probability,
    # Data[1]/Student[0] index aur arr[0] nahi phanste.
    # Literal ke andar quote/ank chalega, baaki mein nahi.
    _type_token = (r"(?:int|str|float|bool|bytes|bytearray|"
                   r"list|dict|tuple|set|frozenset|complex|"
                   r"object|None|Any|Self|[A-Z]\w*|"
                   r"[a-z_]\w*\.[A-Za-z_]\w*)")
    _type_list = (_type_token + r"(?: of [\w, ]+?)?"
                  r"(?:\s*(?:,|\|)\s*" + _type_token +
                  r"(?: of [\w, ]+?)?)*")
    def _typing_repl(match):
        inner = match.group(2).strip()
        inner = inner.replace("|", " ya ")
        inner = re.sub(r"\s+", " ", inner)
        return match.group(1) + " of " + inner
    def _callable_repl(match):
        params = match.group(1).strip()
        if not params:
            params = "koi argument nahi"
        elif params == "...":
            params = "koi bhi argument"
        else:
            params = params.replace("|", " ya ")
        return ("Callable of " + params + ", returns "
                + match.group(2).strip())
    for _ in range(8):
        before = text
        text = re.sub(
            r"\b(list|dict|tuple|set|frozenset|deque|"
            r"defaultdict)\[(" + _type_inner + r")\]",
            r"\1 of \2", text)
        text = re.sub(
            r"\b((?:typing\.|collections\.abc\.)?"
            r"[A-Z][A-Za-z0-9_]+)\[(" + _type_list + r")\]",
            _typing_repl, text)
        text = re.sub(
            r"\bLiteral\[\s*((?:'[^'\n]{1,30}'|"
            r'"[^"\n]{1,30}"|-?\d+(?:\.\d+)?|'
            r"[A-Z]\w*(?:\.[A-Z]\w*)?)"
            r"(?:\s*,\s*(?:'[^'\n]{1,30}'|"
            r'"[^"\n]{1,30}"|-?\d+(?:\.\d+)?|'
            r"[A-Z]\w*(?:\.[A-Z]\w*)?))*)\s*\]",
            lambda m: "Literal of " + re.sub(
                r"['\"]", "", m.group(1)), text)
        text = re.sub(
            r"\bAnnotated\[(" + _type_token +
            r"(?: of [\w, ]+?)?)\s*,\s*([^\[\]\n]{1,60})\]",
            lambda m: ("Annotated of " + m.group(1).strip()
                       + ", " + m.group(2).strip()
                       .strip("'\"")), text)
        text = re.sub(
            r"\bCallable\[\[([^\[\]\n]{0,80})\]\s*,\s*("
            + _type_list + r")\]",
            _callable_repl, text)
        # ... pehle wale niyam se "ellipsis" ban chuka ho
        # sakta hai, dono roop pakdo. tuple[int, ...] bhi:
        # andar ellipsis type nahi hai, isliye aam niyam
        # use index bana deta tha.
        text = re.sub(
            r"\b(tuple|list)\[(" + _type_list +
            r")\s*,\s*(?:\.\.\.|ellipsis)\]",
            r"\1 of \2, ellipsis", text)
        text = re.sub(
            r"\bCallable\[\s*(?:\.\.\.|ellipsis)\s*,\s*("
            + _type_list + r")\]",
            lambda m: ("Callable of koi bhi argument, "
                       "returns " + m.group(1).strip()),
            text)
        if text == before:
            break
    # class inheritance: `class Dog(Animal):` "class Dog of
    # Animal" bolta tha — "of" se student ko parent class
    # samajh nahi aata tha, aur `class C(metaclass=Meta):`
    # mein bracket/colon vaise ke vaise bachte the. Sirf
    # line ke shuru wala class header pakdo (generic [T]
    # samet); prose "The class Dog(Animal) inherits" aur
    # "class 10" nahi phanste. Parent "inherits ..." aur
    # metaclass alag shabdon mein bolo, baaki naam aage ke
    # niyamon se guzrenge.
    def _class_header_repl(match):
        head = "class " + match.group(1)
        if match.group(2):
            head += ", generic " + match.group(2).strip()
        parents = []
        extras = []
        parts = []
        depth = 0
        current = ""
        for ch in match.group(3):
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append(current)
                current = ""
            else:
                current += ch
        parts.append(current)
        for part in parts:
            part = part.strip()
            if not part:
                continue
            if "=" in part:
                key, _, value = part.partition("=")
                extras.append(key.strip() + " " + value.strip())
            else:
                part = re.sub(r"\b([A-Z]\w*)\[([\w, ]+)\]",
                              r"\1 of \2", part)
                parents.append(part)
        if parents:
            head += ", inherits " + ", ".join(parents)
        if extras:
            head += ", " + ", ".join(extras)
        return head + ","
    text = re.sub(
        r"(?m)^[ \t]*class ([A-Za-z_]\w*)"
        r"(?:\[([A-Za-z_][\w, ]{0,40})\])?"
        r"\(([\w.,= \[\]]{1,120})\):",
        _class_header_repl, text)
    # def/class ke generic parameter [T] / [T, U]: poora
    # header yahin shabdon mein badlo, warna baad wale
    # def/index niyam params nigal jate the. Args ke
    # andar ke annotation (items: list of T) aage ke
    # niyamon se guzrenge.
    def _generic_def_repl(match):
        head = match.group(1) + " " + match.group(2) + \
            ", generic " + match.group(3).strip()
        args = match.group(4).strip()
        # Args/return ke andar Box[T] jaisa Capital generic
        # aur b: U jaisa annotation colon bachta tha.
        args = re.sub(r"\b([A-Z]\w*)\[([A-Z]\w*)\]",
                      r"\1 of \2", args)
        args = re.sub(r"(\w): ([A-Z]\w*(?: of [\w,]+)?)"
                      r"(?=,|$)", r"\1 type \2", args)
        if args:
            head += ", of " + args
        if match.group(5):
            ret = re.sub(r"\b([A-Z]\w*)\[([A-Z]\w*)\]",
                         r"\1 of \2", match.group(5).strip())
            head += " returns " + ret
        return head + ","
    text = re.sub(
        r"\b((?:async )?def|class) ([A-Za-z_]\w*)\["
        r"([A-Za-z_][\w, ]{0,40})\]\(([^()\n]{0,120})\)"
        r"(?:\s*->\s*([^\n:]{1,40}))?:",
        _generic_def_repl, text)
    text = re.sub(
        r"\bclass ([A-Za-z_]\w*)\[([A-Za-z_][\w, ]{0,40})\]:",
        r"class \1, generic \2,", text)
    # match/case header: `case _:` mein underscore gayab ho
    # jata tha ("case :"), `case (0, 0):`/`case [a, b]:` mein
    # bracket bachta ya list shabd gayab hota tha, `case
    # 'yes' | 'y':` mein quote bachte the, `case 200 | 201:`
    # mein | "divides" banta tha (pattern mein ye OR hai),
    # aur header ka colon if/for ki tarah comma nahi banta
    # tha. Sirf line ke shuru wala match/case header pakdo;
    # prose "match the following:"/"case study:" (saade
    # shabd, koi chinh nahi) nahi phanste. Guard (`if ...`)
    # wala hissa vaise hi chhodo, | sirf pattern mein "ya".
    def _pattern_words(pat):
        pat = re.sub(r"(?<![\w])_(?![\w])", "wildcard", pat)
        pat = re.sub(r"(['\"])((?:(?!\1).){0,40}?)\1",
                     r"\2", pat)
        pat = pat.replace("|", " ya ")
        # Pattern mein colon sirf dictionary key ka hota hai;
        # vaise chhoda to baad wala type-annotation niyam
        # "k: list" ko "k type list" bana deta tha.
        pat = re.sub(r"([\w])\s*:\s*", r"\1 colon ", pat)
        # Nested pattern: andar wala bracket pehle shabdon mein
        # badlo, phir bahar wala — ek hi pass mein
        # `case [1, [2, 3]]:` ka bahar wala list shabd gayab
        # hota tha, `case {'k': [a, b]}:` mein brace/quote/
        # colon bachta tha, `case ((1, 2), 3):` mein bracket
        # bachta tha aur `case {}:` "empty set" banta tha
        # (pattern mein ye empty dictionary hai).
        for _ in range(8):
            before = pat
            pat = re.sub(r"(?<![\w)\]])\[\s*\]",
                         "empty list", pat)
            pat = re.sub(r"\{\s*\}", "empty dictionary", pat)
            pat = re.sub(r"(?<![\w)\]])\[([^\[\]]+)\]",
                         r"list pattern \1", pat)
            pat = re.sub(r"\{([^{}]+)\}",
                         r"dictionary \1", pat)
            pat = re.sub(r"(?<![\w)\]])\(([^()]*,[^()]*)\)",
                         r"tuple \1", pat)
            pat = re.sub(r"(?<![\w)\]])\((\w+)\)",
                         r"\1", pat)
            if pat == before:
                break
        return re.sub(r"\s+", " ", pat).strip()

    def _match_case_line(line):
        m = re.match(r"^(\s*)(match|case)\s+(.+?):\s*$", line)
        if not m:
            return line
        indent, kw, rest = m.groups()
        if kw == "match":
            if re.fullmatch(r"[A-Za-z]+(?: [A-Za-z]+)+", rest):
                return line
            rest = re.sub(r"(?<![\w)\]])\(([^()]*,[^()]*)\)",
                          r"tuple \1", rest)
            return indent + "match " + rest.strip() + ","
        guard = ""
        gm = re.search(r"\s+if\s+", rest)
        if gm:
            guard = rest[gm.start():]
            rest = rest[:gm.start()]
        if re.fullmatch(r"[A-Za-z]+(?: [A-Za-z]+)+", rest) \
                and " as " not in rest:
            return line
        return indent + "case " + _pattern_words(rest) + guard + ","

    text = "\n".join(_match_case_line(ln)
                     for ln in text.split("\n"))
    # Quoted separator wala join: ','.join(items) awaaz mein
    # ",.join of items" banta tha, ''.join/' '.join mein
    # separator gayab ho jata tha. Sirf chhota chinh/space
    # wala separator pakdo; 'hello'.upper() jaise aam string
    # method aur prose uddharan nahi phanste.
    def _join_repl(match):
        sep = match.group(2)
        if not sep:
            words = "empty string"
        else:
            names = {",": "comma", "-": "hyphen", "_": "underscore",
                     " ": "space", "/": "slash", "|": "pipe",
                     ":": "colon", ";": "semicolon", ".": "dot",
                     "\t": "tab", "\n": "newline"}
            words = " ".join(names.get(ch, ch) for ch in sep)
        return words + " se join("
    text = re.sub(r"(['\"])([,\-_/|:;. \t]{0,4})\1\.join\(",
                  _join_repl, text)
    # Quoted separator wala split: text.split(',') awaaz mein
    # "text dot split of ', '" aur 'a,b'.split(',') mein
    # "a,b prime .split of ," banta tha; space/hyphen wala
    # separator gayab ya chinh bankar bachta tha. Sirf chhota
    # chinh/space/escape wala separator pakdo taaki
    # os.path.split(path), re.split(pattern, text) aur
    # 'hello'.upper() jaise roop na phansein.
    def _split_repl(match):
        sep = match.group(3)
        if not sep:
            words = "empty string"
        else:
            names = {",": "comma", "-": "hyphen", "_": "underscore",
                     " ": "space", "/": "slash", "|": "pipe",
                     ":": "colon", ";": "semicolon", ".": "dot",
                     "\\t": "tab", "\\n": "newline"}
            words = " ".join(names.get(tok, tok) for tok in
                             re.findall(r"\\[nt]|.", sep))
        side = "right se " if match.group(1) == "rsplit" else ""
        out = " ko " + side + words + " par split"
        if match.group(4):
            out += ", zyada se zyada " + match.group(4) + " baar"
        return out
    text = re.sub(r"(['\"])([^'\"]{1,60}?)\1(?=\.r?split\()",
                  r"\2", text)
    text = re.sub(r"\.(r?split)\(\s*(['\"])"
                  r"((?:\\[nt]|[,\-_/|:;. \t]){0,4})\2"
                  r"(?:\s*,\s*(\d+))?\s*\)",
                  _split_repl, text)
    # .format() wala string: 'Hello {}'.format(name) awaaz
    # mein "Hello empty set dot format of name" banta tha,
    # '{0} {1}'.format(x, y) aur '{:.2f}'.format(pi) mein
    # quote/brace/format-spec vaise ke vaise bachte the.
    # Sirf woh quoted string pakdo jiske turant baad
    # .format( ho aur andar {placeholder} ho; {} / {0} ki
    # jagah usi number wala argument bolo, {name} mein naam
    # hi bolo, :.2f jaisa format hissa chhod do. Bina
    # placeholder wala 'hello'.format(), data.format(row)
    # aur prose {important} nahi phanste.
    def _format_string(s):
        out = []
        i = 0
        while i < len(s):
            m = re.match(r"(['\"])((?:(?!\1).){0,120}?)\1"
                         r"\s*\.format\(", s[i:])
            if not m or "{" not in m.group(2):
                out.append(s[i])
                i += 1
                continue
            j = i + m.end()
            depth = 1
            quote = ""
            k = j
            while k < len(s) and depth:
                ch = s[k]
                if quote:
                    if ch == "\\":
                        k += 1
                    elif ch == quote:
                        quote = ""
                elif ch in "'\"":
                    quote = ch
                elif ch in "([{":
                    depth += 1
                elif ch in ")]}":
                    depth -= 1
                    if depth == 0:
                        break
                k += 1
            if depth or k >= len(s):
                out.append(s[i])
                i += 1
                continue
            args = []
            cur = ""
            d2 = 0
            q2 = ""
            for ch in s[j:k]:
                if q2:
                    cur += ch
                    if ch == q2:
                        q2 = ""
                elif ch in "'\"":
                    q2 = ch
                    cur += ch
                elif ch in "([{":
                    d2 += 1
                    cur += ch
                elif ch in ")]}":
                    d2 -= 1
                    cur += ch
                elif ch == "," and d2 == 0:
                    args.append(cur.strip())
                    cur = ""
                else:
                    cur += ch
            if cur.strip():
                args.append(cur.strip())
            pos = [a for a in args
                   if not re.match(r"[A-Za-z_]\w*\s*=(?!=)", a)]
            inner = m.group(2).replace("{{", "\x00") \
                              .replace("}}", "\x01")
            auto = [0]

            def _ph(pm):
                field = re.split(r"[!:\[]", pm.group(1))[0]
                field = field.split(".")[0].strip()
                if field == "":
                    idx = auto[0]
                    auto[0] += 1
                    return pos[idx] if idx < len(pos) \
                        else "placeholder"
                if field.isdigit():
                    idx = int(field)
                    return pos[idx] if idx < len(pos) \
                        else "placeholder"
                return field
            inner = re.sub(r"\{([^{}]*)\}", _ph, inner)
            inner = inner.replace("\x00", "curly brace") \
                         .replace("\x01", "curly brace")
            out.append("format string " + inner.strip())
            i = k + 1
        return "".join(out)
    text = _format_string(text)
    # %-format wala string: 'Hello %s' % name awaaz mein
    # "Hello percent s percent name" banta tha, 'Pi = %.2f'
    # % pi mein "percent dot 2 f" aur %(name)s mein bracket
    # bachta tha. Sirf woh quoted string pakdo jiske andar
    # asli %s/%d/%.2f/%(name)s placeholder ho aur turant
    # baad % ke saath operand (tuple, dict, naam, ank) ho;
    # placeholder ki jagah usi kram wala argument bolo,
    # %(name)s mein naam hi bolo, %% ko percent bolo.
    # Bina placeholder wala '100% sure', aam modulo
    # 10 % 3 aur prose 50% off nahi phanste.
    def _percent_format(s):
        spec = re.compile(
            r"%(?:\((\w+)\))?[#0\- +]*\d*(?:\.\d+)?[diouxXeEfFgGcrsa%]")
        out = []
        i = 0
        while i < len(s):
            m = re.match(r"(['\"])((?:(?!\1).){0,120}?)\1\s*%\s*",
                         s[i:])
            if not m or not any(g != "%" for g in
                                re.findall(r"%[#0\- +]*\d*"
                                           r"(?:\.\d+)?(.)",
                                           m.group(2))):
                out.append(s[i])
                i += 1
                continue
            j = i + m.end()
            args = []
            end = None
            if j < len(s) and s[j] in "({":
                depth = 0
                quote = ""
                k = j
                while k < len(s):
                    ch = s[k]
                    if quote:
                        if ch == "\\":
                            k += 1
                        elif ch == quote:
                            quote = ""
                    elif ch in "'\"":
                        quote = ch
                    elif ch in "([{":
                        depth += 1
                    elif ch in ")]}":
                        depth -= 1
                        if depth == 0:
                            break
                    k += 1
                if depth or k >= len(s):
                    out.append(s[i])
                    i += 1
                    continue
                if s[j] == "(":
                    cur = ""
                    d2 = 0
                    q2 = ""
                    for ch in s[j + 1:k]:
                        if q2:
                            cur += ch
                            if ch == q2:
                                q2 = ""
                        elif ch in "'\"":
                            q2 = ch
                            cur += ch
                        elif ch in "([{":
                            d2 += 1
                            cur += ch
                        elif ch in ")]}":
                            d2 -= 1
                            cur += ch
                        elif ch == "," and d2 == 0:
                            args.append(cur.strip())
                            cur = ""
                        else:
                            cur += ch
                    if cur.strip():
                        args.append(cur.strip())
                end = k + 1
            else:
                am = re.match(r"-?\d+(?:\.\d+)?|[A-Za-z_]\w*"
                              r"(?:\.[A-Za-z_]\w*)*", s[j:])
                if not am:
                    out.append(s[i])
                    i += 1
                    continue
                end = j + am.end()
                # name.upper() jaisa call operand bhi poora lo
                while end < len(s) and s[end] == "(":
                    depth = 0
                    k = end
                    while k < len(s):
                        if s[k] in "([{":
                            depth += 1
                        elif s[k] in ")]}":
                            depth -= 1
                            if depth == 0:
                                break
                        k += 1
                    if depth or k >= len(s):
                        break
                    end = k + 1
                    dm = re.match(r"(?:\.[A-Za-z_]\w*)+", s[end:])
                    if dm:
                        end += dm.end()
                args = [s[j:end]]
            auto = [0]

            def _pspec(pm):
                if pm.group(0) == "%%":
                    return " percent "
                if pm.group(1):
                    return pm.group(1)
                idx = auto[0]
                auto[0] += 1
                return args[idx] if idx < len(args) \
                    else "placeholder"
            inner = spec.sub(_pspec, m.group(2))
            out.append("format string " + inner.strip())
            i = end
        return "".join(out)
    text = _percent_format(text)
    # Ank-group wala underscore: 1_000_000 / 1_00_000 /
    # 3.14_15 awaaz mein "1 000 000" / "3.14 15" banta tha,
    # 0b1010_1010 / 0xFF_FF mein binary/hex shabd bhi gayab
    # ho jata tha. Sirf ank se shuru hone wala literal pakdo
    # aur underscore hata kar poora ank bolo; version_2_0,
    # file_name_2026, dead_beef jaise naam nahi phanste
    # kyunki unmein ank se pehle akshar/underscore hai.
    text = re.sub(r"\b0[xXbBoO][0-9A-Fa-f](?:_?[0-9A-Fa-f])+",
                  lambda m: m.group(0).replace("_", ""), text)
    text = re.sub(r"\b\d(?:_?\d)+(?:\.\d(?:_?\d)+)?(?![0-9_])",
                  lambda m: m.group(0).replace("_", ""), text)
    # Bracket wala walrus: if (n := len(arr)) > 0 mein bahar
    # ke bracket vaise ke vaise bachte the ("if (n walrus
    # assignment len of arr) bada hai 0"), print((n := ...))
    # aur [(n := len(x)), n] mein bhi. Sirf woh bracket hatao
    # jiske andar seedha naam := ho aur jo kisi function-call
    # ka bracket na ho (chipka akshar pehle ho to chhodo);
    # andar ke bracket/quote gin kar sahi band bracket dhundo
    # taaki len(arr), {'a': 1}, input('Naam: ') na tootein.
    # Note: Delhi (a - b, c), student(s), tuple (1, 2) aur
    # aam bracket (a + b) mein := nahi hai, nahi phanste.
    def _walrus_parens(s):
        out = []
        i = 0
        while i < len(s):
            if (s[i] == "(" and (i == 0 or not
                    (s[i - 1].isalnum() or s[i - 1] == "_"))
                    and re.match(r"\(\s*[A-Za-z_]\w*\s*:=",
                                 s[i:])):
                depth = 0
                quote = ""
                j = i
                while j < len(s):
                    ch = s[j]
                    if quote:
                        if ch == "\\":
                            j += 1
                        elif ch == quote:
                            quote = ""
                    elif ch in "'\"":
                        quote = ch
                    elif ch in "([{":
                        depth += 1
                    elif ch in ")]}":
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                if j < len(s) and s[j] == ")":
                    # Andar upar-star par comma ho to ye
                    # tuple hai, walrus bracket nahi:
                    # ((v := x), 3) mein andar wala bracket
                    # hatne ke baad bahar wala (v := x, 3)
                    # ban kar woh bhi hat jata tha aur
                    # "tuple" shabd gayab ho jata tha.
                    # Nested bracket ke comma (n := (1, 2))
                    # gahrai mein hain, woh nahi rokte.
                    inner = s[i + 1:j]
                    depth2 = 0
                    quote2 = ""
                    top_comma = False
                    for ch2 in inner:
                        if quote2:
                            if ch2 == quote2:
                                quote2 = ""
                        elif ch2 in "'\"":
                            quote2 = ch2
                        elif ch2 in "([{":
                            depth2 += 1
                        elif ch2 in ")]}":
                            depth2 -= 1
                        elif ch2 == "," and depth2 == 0:
                            top_comma = True
                            break
                    if not top_comma:
                        out.append(inner)
                        i = j + 1
                        continue
            out.append(s[i])
            i += 1
        return "".join(out)
    for _ in range(4):
        stripped = _walrus_parens(text)
        if stripped == text:
            break
        text = stripped
    # Walrus chinh yahin shabdon mein badal do: bracket hatne
    # ke baad dict ke andar {'k': v := x} mein dusra colon
    # dict-colon samajh kar "v colon barabar x" banta tha,
    # index arr[i := 2] mein "i se barabar 2" (slice wala
    # se) aur slice arr[1: (i := 3)] mein "step barabar"
    # banta tha, kyunki := badalne wala niyam bahut neeche
    # tha aur dict/index/slice niyam pehle colon tod dete
    # the. Shabdon mein colon/barabar chinh nahi hai, isliye
    # aage ke niyam use nahi todte. Samay 10:30, ratio 3:2,
    # slice arr[1:2] aur type age: int mein := hai hi nahi,
    # nahi phanste. Neeche wala := niyam suraksha ke liye
    # vaise hi rehta hai.
    text = re.sub(r"\s*:=\s*", " walrus assignment ", text)
    text = re.sub(r"&(?:#\d{1,7}|#[xX][0-9A-Fa-f]{1,6}|"
                  r"[A-Za-z][A-Za-z0-9]{1,31});",
                  lambda m: html.unescape(m.group(0)), text)
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    # Determinant wali khadi rekha table-niyam se pehle
    # pakdo: det(A) = |A| line pipe par khatm hoti hai,
    # table samajh kar ", A" ban jati thi. determinant |A|
    # bhi "determinant of A" bolo; akela |A| = 5 mod hi
    # rahe, woh nahi phansta.
    text = re.sub(r"\b(det|determinant)\s*\(\s*([A-Z])\s*\)"
                  r"\s*=\s*\|\s*\2\s*\|",
                  r"\1(\2) = determinant of \2", text,
                  flags=re.I)
    text = re.sub(r"\b(?:det|determinant)(?:\s+of)?\s*"
                  r"\|\s*([A-Z])\s*\|",
                  r"determinant of \1", text, flags=re.I)
    # mod/modulus/absolute value ke saath wali khadi rekha
    # bhi table samajh kar "mod, x" ban jati thi. Shabd ke
    # baad ganit-roop andar wala |...| ho to "mod of x"
    # bolo; table wali | Name | Age | aur akela |x| nahi
    # phanste kyunki unke pehle ye shabd nahi hote. Akela
    # absolute |x| bhi "absolute, x" banta tha, use bhi
    # absolute value of x bolo.
    def _mod_word_repl(m):
        word = m.group(1).lower()
        if word in ("abs", "absolute"):
            word = "absolute value"
        return word + " of " + m.group(2)
    text = re.sub(
        r"\b(mod|modulus|absolute value|absolute|abs)"
        r"(?:\s+of)?\s*"
        r"\|\s*(-?[\w.]+(?:\s*[-+*/^]\s*-?[\w.]+)*)\s*\|",
        _mod_word_repl, text, flags=re.I)
    def _table_line(line):
        stripped = line.strip()
        if stripped.count("|") < 2:
            return line
        if stripped.startswith("||") or stripped.endswith("||"):
            return line
        if not (stripped.startswith("| ") or stripped.endswith("|")):
            return line
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 2:
            return line
        if cells and all(re.fullmatch(r":?-{1,}:?", c) for c in cells):
            return ""
        if any(re.fullmatch(r"[+\-*/=<>]+", c) for c in cells if c):
            return line
        return ", ".join(c for c in cells if c)
    text = "\n".join(_table_line(line) for line in text.split("\n"))
    # Tag ke attribute sirf naam=maan wale pakdo: pehle
    # "(?:\s[^>]*)?" tha, isliye ganit "a<b aur a>b" mein
    # "<b aur a>" ko b tag (aur/a uske attribute) samajh kar
    # beech ka "aur a" kha jata tha, sirf "a b" bachta tha.
    # "a <p aur b> c" aur "x<i aur y>z" bhi vaise hi phanste
    # the. Asli tag ke attribute href="..."/class="box"/
    # colspan=2 jaise barabar wale hote hain; bina barabar
    # wale shabd ganit/Hinglish hi maano.
    text = re.sub(r"</?(?:b|i|u|s|strong|em|br|p|div|span|ul|ol|li|"
                  r"h[1-6]|code|pre|a|table|thead|tbody|tr|td|th|"
                  r"sub|sup|small|mark|blockquote|hr)"
                  r"(?:\s+[A-Za-z][A-Za-z0-9_-]*\s*=\s*"
                  r"(?:\"[^\"]*\"|'[^']*'|[^\s>\"']+))*\s*/?>",
                  " ", text, flags=re.I)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    # Suchi wale chinh professor na bole: line ki shuruaat ka
    # "- pehla point" dash, "a) option" / "(a) option" bracket
    # aur "i) point" vaise ke vaise bachte the. Bullet ke baad
    # kam se kam do akshar wala shabd ho tabhi hatao taaki
    # "- x + y = 0" wala ganit aur "-5 degree" na phanse;
    # akshar/roman wala marker ank ki tarah rakho, sirf bracket
    # hata kar comma lagao. Ank wala "1. pehla" vaise hi sahi
    # bolta hai, use chhua nahi.
    # Aadha-band antaral aur point/tuple bracket suchi-marker
    # niyam se PEHLE badlo: warna [0, 1) ka "1)" aur
    # tuple (1, 2, 3) ka "3)" suchi-marker ban kar comma
    # ban jata tha aur bracket ka matlab kho jata tha.
    # Aadha-band antaral [0, 1) / (0, 1] upar wale niyam se
    # nahi phansta tha: bracket gayab hokar "interval 0, 1,"
    # ya "(0, 1" bachta tha, matlab hi kho jata tha. Kaun sa
    # sira band/khula hai saaf bolo.
    # Sirf interval/antaral shabd par aadha-band roop banta
    # tha; x ∈ [0, 5] mein band hona gayab ("belongs to
    # 0, 5"), x ∈ (0, 5) mein bracket vaise ke vaise,
    # domain (-∞, ∞) aur range [-1, 1] bhi toote the.
    # Ab ∈/∉, belongs to aur interval/antaral/domain/range
    # (is/hai ke saath bhi) ke baad wala do-sira bracket
    # chaaron roop mein bolo. Sira sirf ank/akshar/infinity
    # ho tabhi, taaki list [1, 2, 3], point (3, 4),
    # f(2, 3), pages [5, 6] aur range(1, 10) na phansein;
    # -∞ ka minus bhi yahin shabdon mein karo.
    def _interval_repl(m):
        kind = {("[", "]"): "band", ("(", ")"): "khula",
                ("[", ")"): "left band right khula",
                ("(", "]"): "left khula right band"}[
                    (m.group("open"), m.group("close"))]
        ends = [e.replace("-∞", "minus infinity")
                  .replace("∞", "infinity")
                for e in (m.group("a"), m.group("b"))]
        ctx = m.group("ctx") or m.group("ctx2")
        return (f"{ctx} {ends[0]} se {ends[1]} "
                f"tak, {kind}")
    # Shabd wale sandarbh ke baad space lazmi hai, warna
    # code wala range(1, 10) bhi interval ban jata tha;
    # ∈/∉ chipka hua bhi interval hi hota hai.
    text = re.sub(
        r"(?:(?P<ctx>\b(?:interval|antaral|domain|range)"
        r"(?:\s+(?:is|hai))?|\bbelongs to)\s+"
        r"|(?P<ctx2>[∈∉])\s*)"
        r"(?P<open>[\[(])\s*"
        r"(?P<a>-?(?:\d+(?:\.\d+)?|[A-Za-z]|∞|π))\s*,\s*"
        r"(?P<b>-?(?:\d+(?:\.\d+)?|[A-Za-z]|∞|π))\s*"
        r"(?P<close>[\])])",
        _interval_repl, text, flags=re.I)
    # Bina sandarbh shabd ke infinity-sira wala interval
    # (-∞, 0) / [0, ∞) / (-∞, ∞) bracket samet bachta tha.
    # Ek sira ∞ ho to ye point/list ho hi nahi sakta, isliye
    # bina ctx ke bhi wahi band/khula roop bolo; point
    # (3, 4) aur list [1, 2, 3] nahi phanste.
    def _inf_interval_repl(m):
        kind = {("[", "]"): "band", ("(", ")"): "khula",
                ("[", ")"): "left band right khula",
                ("(", "]"): "left khula right band"}[
                    (m.group("open"), m.group("close"))]
        ends = [e.replace("-∞", "minus infinity")
                  .replace("∞", "infinity")
                for e in (m.group("a"), m.group("b"))]
        return f"{ends[0]} se {ends[1]} tak, {kind}"
    text = re.sub(
        r"(?P<open>[\[(])\s*"
        r"(?P<a>-?(?:\d+(?:\.\d+)?|[A-Za-z]|∞|π))\s*,\s*"
        r"(?P<b>-?(?:\d+(?:\.\d+)?|[A-Za-z]|∞|π))\s*"
        r"(?P<close>[\])])",
        lambda m: (_inf_interval_repl(m)
                   if "∞" in (m.group("a") + m.group("b"))
                   else m.group(0)),
        text)
    # Point/coordinate ke bracket vaise ke vaise bachte the:
    # point (3, 4), point A(2, 3), origin (0, 0), ordered
    # pair (a, b), tuple (1, 2, 3). Sirf in sandarbh shabdon
    # ke baad comma wala bracket kholo; function h(x, y),
    # Section 5(a) aur aam (hello) nahi phanste.
    text = re.sub(
        r"\b(point|coordinate|vertex|centre|center|origin|"
        r"bindu|ordered pair|tuple)\s+([A-Z])?\s*"
        r"\(\s*([^()]*,[^()]*)\)",
        lambda m: (m.group(1) + " " +
                   ((m.group(2) + " ") if m.group(2) else "") +
                   m.group(3).strip()),
        text, flags=re.I)
    # Unpacking ka pehla star galat bolta tha: [*a, *b]
    # "list guna a, star b", {**d1, **d2} mein pehla
    # double-star gayab, {*a, *b} aur (*a, *b) bhi toote
    # the — list/dict/set/tuple niyam star wale roop se
    # pehle chal jate the aur baad wala guna niyam pehle
    # star ko guna bana deta tha. Bracket/comma ke turant
    # baad wala *name/**name (aage comma/band bracket ya
    # call bracket ho) yahin "star/double star name" karo;
    # guna a * b, markdown *shabd*/**shabd** (naam ke baad
    # band star) aur power a ** b nahi phanste.
    text = re.sub(r"([{\[(,]\s*)\*\*([A-Za-z_]\w*)"
                  r"(?=[\s,)\]}]|\()", r"\1double star \2", text)
    text = re.sub(r"([{\[(,]\s*)\*(?!\*)([A-Za-z_]\w*)"
                  r"(?=[\s,)\]}]|\()", r"\1star \2", text)
    # Generator expression ka bracket bachta tha jab iterable
    # call ho: (i for i in range(5)) "(i for i in range of 5)",
    # (len(x) for x in data), (k for k, v in d.items()) aur
    # print((i for i in range(5))) sab toote the; comma wala
    # (a+b for a, b in pairs) aur list iterable wala
    # (x for x in [1, 2, 3]) neeche tuple ban jata tha. Isliye
    # generator niyam tuple se PEHLE chalao, andar ek star ke
    # call bracket (range(5), len(x), d.items()) sambhal kar.
    # Bracket se pehle wala hissa loop variable rakhe ya
    # operator/call/dot wala ho tabhi bolo, taaki
    # "(books for students in school)" jaisi prose na phanse.
    def _early_gen_words(match):
        left, var = match.group(1).strip(), match.group(2)
        if not (re.search(r"\b" + re.escape(var) + r"\b", left)
                or re.search(r"[*+/%.()\d_]", left)):
            return match.group(0)
        return ("generator comprehension " + left + " for "
                + var + match.group(3))
    # Call ke bracket ko generator mat samjho: sum(i for i in
    # range(5)) mein bracket sum ka hai, usse pehle naam chipka
    # hota hai; asli generator bracket se pehle space/barabar/
    # dusra bracket hota hai.
    text = re.sub(r"(?<![A-Za-z0-9_])\(((?:[^(),()]|\([^()]*\))+?)\s+for\s+"
                  r"([A-Za-z_]\w*)"
                  r"((?:\s*,\s*[A-Za-z_]\w*)*\s+in\b"
                  r"(?:[^()]|\([^()]*\)){1,140}?)\)",
                  _early_gen_words, text)
    # Khaali constructor sirf naam bolta tha: empty = set()
    # "empty barabar set", cache = dict() "cache barabar
    # dict", items = list() "items barabar list" — jabki
    # [] "empty list" aur () "empty tuple" bolta hai. Code
    # sandarbh (barabar/return/bracket/comma/colon ke baad)
    # mein khaali set/dict/list/frozenset constructor ko
    # "empty set/dictionary/list/frozenset" bolo. Prose
    # "The set() function creates a set" aur line-shuru
    # "list() khaali list banata hai" nahi phanste; argument
    # wala set([1, 2]) / dict(a=1) bhi nahi phansta.
    # set() ke liye NBSP wala "empty set" rakho: neeche list
    # ke andar wala {} (khaali dictionary) "empty set" se
    # "empty dictionary" banta hai, asal set() usmein na
    # phanse; ant mein split/join NBSP ko aam space kar deta
    # hai, isliye awaaz mein "empty set" hi sunta hai.
    # Usi tarah khaali str()/bytes()/bytearray() bhi sirf
    # naam bolte the: x = str() "x barabar str", b = bytes()
    # "b barabar bytes" — inhe "empty string/bytes/bytearray"
    # bolo.
    # int()/float()/bool()/complex() khaali nahi hote, ye
    # asal value dete hain: int() = 0, float() = 0.0,
    # bool() = False, complex() = 0j. Pehle sirf naam sunta
    # tha ("x barabar int"), student ko value pata nahi
    # chalti thi — isliye value samet bolo: "zero int",
    # "zero point zero float", "False bool", "zero complex".
    _empty_ctor = {"set": "empty\u00a0set",
                   "dict": "empty dictionary",
                   "list": "empty list",
                   "frozenset": "empty frozenset",
                   "str": "empty string",
                   "bytes": "empty bytes",
                   "bytearray": "empty bytearray",
                   "int": "zero int",
                   "float": "zero point zero float",
                   "bool": "False bool",
                   "complex": "zero complex"}
    text = re.sub(
        r"(=|\(|,|\[|\{|:|\breturn\b|\belse\b)"
        r"\s*(set|dict|list|frozenset|str|bytes|bytearray|int|float|bool|complex)\(\s*\)",
        lambda m: m.group(1) + " " + _empty_ctor[m.group(2)],
        text)
    # Imaginary literal chipka bachta tha: z = 3 + 4j
    # "3 plus 4j", x = 2.5j / return 4j / [1j, 2j] mein bhi
    # j alag shabd nahi banta tha, student ko imaginary
    # hissa samajh nahi aata tha. Code sandarbh (barabar/
    # operator/bracket/comma/colon/return ke baad) mein
    # ank ke chipke chhote j ko "imaginary" bolo:
    # "3 plus 4 imaginary". Bada J nahi pakda — physics
    # mein Energy = 4J "4 joule" hi rahe; prose Chapter 4j /
    # Room 4j aur naam wala bj bhi nahi phanste.
    # Vector wala 2i + 3j + 4k mein j unit vector hai,
    # imaginary nahi — i/k coefficient saath ho ya "unit
    # vector" likha ho to imaginary wala niyam mat lagao;
    # neeche coefficient niyam use "3 j" bol dega.
    _vector_ctx = bool(
        re.search(r"\b\d+\s*[ik]\b[^.]{0,40}\b\d+j\b"
                  r"|\b\d+j\b[^.]{0,40}\b\d+\s*[ik]\b"
                  r"|\bunit vectors?\b", text, flags=re.I))
    if not _vector_ctx:
        text = re.sub(
            r"(=|\+|-|\*|/|%|\(|\[|\{|,|:|\breturn\b|\belse\b)"
            r"\s*(\d[\d_]*(?:\.\d*)?|\.\d+)"
            r"((?:[eE][+-]?\d+)?)j(?![A-Za-z0-9_])",
            lambda m: (("minus" if m.group(1) == "-" else m.group(1))
                       + " " + m.group(2).rstrip(".")
                       + m.group(3) + " imaginary"),
            text)
    # Matrix galat bolta tha: A = [[1, 2], [3, 4]] "list
    # list 1, 2, list 3, 4", matrix [[a, b], [c, d]] bhi
    # wahi, MATLAB wala A = [1 2; 3 4] "list 1 2; 3 4",
    # 3 × 3 matrix "3 guna 3" aur m x n matrix mein x
    # vaise ka vaisa, det(A) = |A| mein pipe gayab hokar
    # ", A" bachta tha. Sirf pakka matrix sandarbh pakdo:
    # pehle matrix shabd ho ya bade akshar ko barabar se
    # diya ho; code wali arr = [[1, 2], [3, 4]] nested
    # list aur quote wali rows nahi phanste. Row ke andar
    # sirf ank/akshar wale element hon tabhi bolo.
    text = re.sub(
        r"\b(\d+|[a-z])\s*[×x]\s*(\d+|[a-z])\s+"
        r"(matrix|matrices)\b",
        r"\1 by \2 \3", text, flags=re.I)
    text = re.sub(
        r"\b(matrix|matrices)\s+of\s+order\s+"
        r"(\d+|[a-z])\s*[×x]\s*(\d+|[a-z])\b",
        r"\1 of order \2 by \3", text, flags=re.I)
    def _matrix_rows(rows):
        return "; ".join(
            "row %d: %s" % (i + 1, ", ".join(row))
            for i, row in enumerate(rows))
    def _atom_row(body, sep):
        parts = [p.strip() for p in re.split(sep, body)
                 if p.strip()]
        if not parts or len(parts) > 8:
            return None
        if all(re.fullmatch(r"-?\d+(?:\.\d+)?|"
                            r"[A-Za-z](?:_\{?[A-Za-z0-9]+\}?)?",
                            p) for p in parts):
            return parts
        return None
    def _matrix_ctx(before):
        if re.search(r"\b(matrix|matrices)\b[^.\n]{0,40}$",
                     before, flags=re.I):
            return "word"
        if re.search(r"(?<![A-Za-z])[A-Z]\s*=\s*$", before):
            return "assign"
        return None
    def _nested_matrix(text):
        out, i = [], 0
        pat = re.compile(r"\[\s*\[([^\[\]]*)\]"
                         r"(?:\s*,\s*\[([^\[\]]*)\])+\s*\]")
        while i < len(text):
            m = pat.match(text, i)
            if m:
                inner = text[m.start() + 1:m.end() - 1]
                row_bodies = re.findall(r"\[([^\[\]]*)\]",
                                        inner)
                rows = [_atom_row(b, r",") for b in row_bodies]
                ctx = _matrix_ctx(text[max(0, i - 60):i])
                if ctx and len(rows) >= 2 and all(rows):
                    out.append((" " if ctx == "word"
                                else " matrix, ")
                               + _matrix_rows(rows) + " ")
                    i = m.end()
                    continue
            out.append(text[i]); i += 1
        return "".join(out)
    text = _nested_matrix(text)
    def _matlab_matrix(m):
        rows = [_atom_row(b, r"\s+")
                for b in m.group(2).split(";")]
        if len(rows) < 2 or not all(rows):
            return m.group(0)
        return (m.group(1) + " matrix, "
                + _matrix_rows(rows) + " ")
    text = re.sub(
        r"((?<![A-Za-z])[A-Z]\s*=)\s*"
        r"\[([^\[\];]+(?:;[^\[\];]+)+)\]",
        _matlab_matrix, text)
    # A_{ij} / a_{ij} "A ij" chipka bolta tha; index wale
    # do akshar alag-alag bolo. Naam wala subscript
    # x_{max} nahi phansta (sirf i/j/k/m/n joda).
    text = re.sub(r"\b([A-Za-z])_\{\s*([ijkmn])([ijkmn])\s*\}",
                  r"\1 \2 \3", text)
    # Code wala tuple literal bracket/quote samet bachta tha:
    # point = (3, 4), data = (1, 'a', True), return (a, b),
    # for (i, j) in pairs, (a, b) = (b, a), empty = () aur
    # print((1, 2)) mein bracket awaaz mein rukawat bante the.
    # Sirf code sandarbh pakdo: barabar ke baad, return/for ke
    # baad, barabar se pehle (unpacking), ya kisi bade bracket/
    # list ke andar wala joda. Function call max(3, 5), f(x, y),
    # prose Delhi (India, capital) aur grouping (a + b) nahi
    # phanste. Tuple ke andar ke quote bhi hatao.
    def _tuple_inner(inner):
        # Tuple ke andar quote wale set ka set shabd gayab
        # tha: ({'x', 'y'}, {'z'}) "tuple set x, y, z" aur
        # ({'x'}, {'y'}) "tuple x , y" banta tha — quote pehle
        # hatne se baad wala set-niyam ek-akshar item nahi
        # pakadta tha. Colon wala brace (dict) aur for wala
        # (comprehension) chhodo; {name} placeholder (bina
        # comma/quote/ank) bhi nahi phansta.
        def _set_in_tuple(match):
            body = match.group(1)
            if ":" in body or re.search(r"\bfor\b", body):
                return match.group(0)
            if not body.strip():
                return "empty dictionary"
            if "," in body or "'" in body or '"' in body \
                    or body.strip().isdigit():
                return "set " + body.replace("'", "").replace(
                    '"', "").strip()
            return match.group(0)
        inner = re.sub(r"\{([^{}]*)\}", _set_in_tuple, inner)
        inner = re.sub(r"'([^']{1,40})'|\"([^\"]{1,40})\"",
                       lambda m: m.group(1) or m.group(2), inner)
        # Tuple ke andar wali list ka bracket gayab ho jata
        # tha: ([1, 2], 3) sirf "tuple 1, 2, 3" aur ([], 3)
        # sirf "tuple , 3" banta tha. Element ki shuruaat
        # wala [...] "list ..." bolo (khaali ho to "empty
        # list"); arr[0] jaisa index (naam se chipka [) nahi
        # phansta.
        # Tuple ke andar nested tuple bracket samet bachta
        # tha: (1, (2, 3)) set ke andar "set" gayab karke
        # "(1, tuple 2, 3)" banta tha. Code-jaisa andar
        # (ank/chhota naam/quote/list/set) ho tabhi "tuple
        # ..." bolo; prose (Delhi, India) nahi phansta.
        def _nested_tuple(match):
            body = match.group(1)
            # Khaali tuple andar ho to bracket bachta tha:
            # {((), 3), (4, 5)} ka pehla joda "tuple (), 3"
            # banta tha. Khaali body = "empty tuple" bolo.
            if not body.strip():
                return "empty tuple"
            if "," not in body:
                return match.group(0)
            for part in body.split(","):
                part = part.strip()
                if part and not re.fullmatch(
                        r"-?\d+(?:\.\d+)?|'[^']*'|\"[^\"]*\"|"
                        r"[a-z_]\w*|[A-Z]|True|False|None|"
                        r"\[[^\[\]]*\]|\{[^{}]*\}", part):
                    return match.group(0)
            return "tuple " + _tuple_inner(body)
        inner = re.sub(r"\(([^()]*)\)", _nested_tuple, inner)
        def _lst_repl(match):
            body = match.group(2).strip()
            if not body:
                return match.group(1) + "empty list"
            # List ke andar list: [[1, 2], [3, 4]] ka bahar
            # wala "list" gayab tha. Andar wali list sirf
            # element-shuruaat par bolo, arr[0] index nahi.
            body = re.sub(r"(^|,\s*)\s*\[([^\[\]]*)\]",
                          lambda m: (m.group(1) + "list " +
                                     m.group(2).strip()), body)
            return match.group(1) + "list " + body
        # Space wala tuple ( [1, 2], 3 ) mein pehli list ka
        # "list" shabd gayab tha kyunki inner space se shuru
        # hota tha aur ^ ke turant baad [ nahi milta tha;
        # ( [], 3 ) sirf "tuple , 3" banta tha. Shuruaat/
        # comma ke baad ke space bhi khaao — arr[0] index
        # (naam se chipka [) ab bhi nahi phansta.
        for _ in range(3):
            new_inner = re.sub(
                r"(^|,\s*)\s*\[((?:[^\[\]]|\[[^\[\]]*\])*)\]",
                _lst_repl, inner)
            if new_inner == inner:
                break
            inner = new_inner
        return inner.strip().strip(",").strip()
    def _tuple_repl(prefix):
        def repl(match):
            inner = match.group(1)
            if not inner.strip():
                return prefix + "empty tuple"
            if "," not in inner:
                return match.group(0)
            return prefix + "tuple " + _tuple_inner(inner)
        return repl
    # Set ke andar tuple: {(1, 2), (3, 4)} sirf "tuple 1, 2,
    # tuple 3, 4" banta tha — bahar wala "set" shabd gayab,
    # aur list/dict ke andar wala poora roop toot jata tha.
    # Har joda code-jaisa (ank/chhota naam/quote) ho tabhi
    # "set tuple ..." bolo; tuple-key dict {(1, 2): 'a'}
    # colon ki wajah se pattern se bahar rehta hai, prose
    # wale bade naam wale jode bhi nahi phanste. Jode ke
    # andar list/set wala hissa bhi code-jaisa maano:
    # {([1, 2], 3), (4, 5)} pehle "tuple list 1, 2, 3,
    # tuple 4, 5" banta tha (set gayab), ab "set tuple
    # list 1, 2, 3, tuple 4, 5" bolta hai. Comma sirf
    # bracket-gahrai zero par kaato, warna [1, 2] ke
    # tukde alag-alag jaanche jayenge.
    def _split_top(text):
        parts = []
        depth = 0
        current = ""
        for ch in text:
            if ch in "[({":
                depth += 1
            elif ch in "])}":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append(current)
                current = ""
            else:
                current += ch
        parts.append(current)
        return [p.strip() for p in parts if p.strip()]
    def _code_atom(part, depth=0):
        if re.fullmatch(
                r"-?\d+(?:\.\d+)?|'[^']*'|\"[^\"]*\"|"
                r"[a-z_]\w*|[A-Z]|True|False|None|"
                r"\{[^{}]*\}|\(\)|\[\]|\{\}|"
                r"empty (?:tuple|list|dictionary|set)", part):
            return True
        if depth >= 2:
            return False
        if (part.startswith("(") and part.endswith(")")) or \
                (part.startswith("[") and part.endswith("]")):
            inner_parts = _split_top(part[1:-1])
            return bool(inner_parts) and all(
                _code_atom(p, depth + 1) for p in inner_parts)
        return False
    # Tuple/set ke andar call/constructor wala hissa ho to
    # bahar ke bracket bach jate the: (frozenset({1, 2}), 3)
    # "(frozenset of set 1, 2, 3)", {'a': (frozenset({1}), 2)}
    # mein quote/colon samet, aur {frozenset({1}),
    # frozenset({2})} mein bahar wala "set" gayab tha —
    # andar ke bracket ki wajah se upar wale [^()]* niyam
    # nahi phanste the. Code sandarbh (barabar/return/colon/
    # list-comma/in) mein ek-star nested bracket wala poora
    # group pakdo; har hissa code-jaisa ya chhote naam wala
    # call ho tabhi "tuple/set ..." bolo. Prose bade naam
    # (Delhi, India), dict colon aur comprehension for
    # nahi phanste.
    def _code_part(part, depth=0):
        if _code_atom(part):
            return True
        # Walrus wala hissa: ((v := len(arr)), 3) mein
        # bracket hatne ke baad hissa "v walrus assignment
        # len(arr)" banta hai — call hai par shuruaat naam
        # + walrus shabdon se hai, isliye tuple/set shabd
        # gayab ho jata tha.
        if re.fullmatch(r"[a-z_]\w* walrus assignment .+",
                        part):
            return True
        if depth >= 2:
            return False
        if (part.startswith("(") and part.endswith(")")) or \
                (part.startswith("[") and part.endswith("]")):
            inner_parts = _split_top(part[1:-1])
            return bool(inner_parts) and all(
                _code_part(p, depth + 1) for p in inner_parts)
        call = re.fullmatch(
            r"[a-z_]\w*(?:\.[a-z_]\w*)?\((.*)\)", part,
            flags=re.S)
        if not call:
            return False
        inner = call.group(1).strip()
        if not inner:
            return True
        for arg in _split_top(inner):
            arg = re.sub(r"^[a-z_]\w*\s*=\s*", "", arg)
            if not _code_part(arg, depth + 1):
                return False
        return True
    def _call_group_repl(word, pattern, opener, closer):
        def repl(match):
            body = match.group(2)
            parts = _split_top(body)
            if len(parts) >= 2 and \
                    any(re.search(r"[a-z_]\w*\(", part)
                        for part in parts) and \
                    all(_code_part(part) for part in parts):
                return (match.group(1) + word + " " +
                        body.strip())
            # Bahar wala group na phanse (dict {'a': {...}})
            # to andar wale group ko mauka do, warna poora
            # match andar wale ko kha jata tha.
            inner_new = re.sub(pattern, repl, body)
            if inner_new != body:
                return (match.group(1) + opener + inner_new +
                        closer)
            return match.group(0)
        return repl
    _tuple_call_pattern = (
        r"(=\s*|\breturn\s+|:\s*|\bin\s+|\btuple\s+|"
        r"[\[\(,]\s*)"
        r"\(((?:[^()]|\((?:[^()]|\([^()]*\))*\))*)\)")
    _set_call_pattern = (
        r"(=\s*|\breturn\s+|:\s*|[\[,]\s*)"
        r"\{((?:[^{}]|\{[^{}]*\})*)\}")
    for _ in range(2):
        text = re.sub(
            _tuple_call_pattern,
            _call_group_repl("tuple", _tuple_call_pattern,
                             "(", ")"), text)
    text = re.sub(
        _set_call_pattern,
        _call_group_repl("set", _set_call_pattern,
                         "{", "}"), text)
    def _set_tuple_repl(match):
        # Bahar wale {} hata kar depth-zero comma par jode
        # kaato — nested tuple (1, (2, 3)) aur list-of-lists
        # ([[1, 2], [3, 4]], 5) wale jode pehle pattern se
        # bahar reh jate the aur "set" shabd gayab ho jata
        # tha. Har hissa code-jaisa ho tabhi badlo.
        body = match.group(0).strip()[1:-1]
        groups = _split_top(body)
        inners = []
        for group in groups:
            if not (group.startswith("(")
                    and group.endswith(")")):
                return match.group(0)
            inner = group[1:-1]
            parts = _split_top(inner)
            if len(parts) < 2:
                return match.group(0)
            if not all(_code_atom(p) for p in parts):
                return match.group(0)
            inners.append(inner)
        return "set " + ", ".join(
            "tuple " + _tuple_inner(inner) for inner in inners)
    text = re.sub(
        r"\{\s*\((?:[^()\[\]{}]|\[(?:[^\[\]]|"
        r"\[[^\[\]]*\])*\]|\{[^{}]*\}|\([^()]*\))*\)"
        r"(?:\s*,\s*\((?:[^()\[\]{}]|\[(?:[^\[\]]|"
        r"\[[^\[\]]*\])*\]|\{[^{}]*\}|\([^()]*\))*\))*"
        r"\s*\}",
        _set_tuple_repl, text)
    # Bade bracket/list ke andar wale jode pehle (nested tuple
    # a = ((1, 2), (3, 4)), list [(1, 2), (3, 4)],
    # print((1, 2))): andar wala pehle badle to bahar wala
    # bhi agle niyam se badal jata hai.
    # Khaali tuple kisi bade bracket ke andar ho to bhi
    # bracket bachta tha: ((), 3), [(), ()], print(((), 3))
    # aur return ((), ()) sab vaise ke vaise rehte the —
    # andar comma na hone se niyam chhod deta tha. Khaali
    # body ko "empty tuple" bolo, phir bahar wala tuple
    # agle chakkar/niyam se khul jata hai.
    for _ in range(3):
        text = re.sub(r"([\[\(,]\s*)\(([^()]*)\)",
                      lambda m: (m.group(1) + "empty tuple"
                                 if not m.group(2).strip()
                                 else m.group(1) + "tuple " +
                                 _tuple_inner(m.group(2))
                                 if "," in m.group(2)
                                 else m.group(0)), text)
    # Dict value / set / comprehension iterable wala tuple
    # bachta tha: {'a': (1, 2)}, {(1, 2), (3, 4)} ka pehla
    # joda, [x for x in (1, 2)]. Colon/in/{ ke baad sirf
    # code-jaisa andar (ank, chhota naam, quote) ho tabhi
    # tuple bolo; prose "Note: (Delhi, India)" aur
    # "in (Delhi, India)" nahi phanste.
    def _code_tuple(inner):
        if not inner.strip():
            return True
        if "," not in inner:
            return False
        # Andar wale bracket ke comma par tukde na tootein:
        # ([1, 2], 3) jaisa tuple bhi code-jaisa maano.
        parts = []
        depth = 0
        current = ""
        for ch in inner:
            if ch in "[({":
                depth += 1
            elif ch in "])}":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append(current)
                current = ""
            else:
                current += ch
        parts.append(current)
        for part in parts:
            part = part.strip()
            if not part:
                continue
            if re.fullmatch(r"-?\d+(?:\.\d+)?|'[^']*'|"
                            r'"[^"]*"|[a-z_]\w*|[A-Z]|'
                            r"True|False|None|"
                            r"\[[^\[\]]*\]|\{[^{}]*\}|\(\)|"
                            r"empty (?:tuple|list|dictionary|set)",
                            part):
                continue
            return False
        return True
    for _ in range(3):
        text = re.sub(
            r"([:{]\s*|\bin\s+)\(([^()]*)\)",
            lambda m: (m.group(1) + ("empty tuple"
                                     if not m.group(2).strip()
                                     else "tuple " +
                                     _tuple_inner(m.group(2)))
                       if _code_tuple(m.group(2))
                       else m.group(0)), text)
    text = re.sub(r"(?<==)\s*\(([^()]*)\)",
                  _tuple_repl(" "), text)
    text = re.sub(r"\breturn\s+\(([^()]*)\)",
                  _tuple_repl("return "), text, flags=re.I)
    text = re.sub(r"\bfor\s+\(([^(),]+,[^()]*)\)(?=\s+in\b)",
                  lambda m: "for " + _tuple_inner(m.group(1)),
                  text, flags=re.I)
    text = re.sub(r"(^|[\s;])\(([^(),]+,[^()]*)\)(?=\s*=)",
                  lambda m: (m.group(1) + "tuple " +
                             _tuple_inner(m.group(2))), text)
    text = re.sub(r"\btuple\s*\(\s*\)", "empty tuple",
                  text, flags=re.I)
    # assert ka sandesh quote samet bachta tha:
    # assert x > 0, 'x positive hona chahiye'. Sirf assert
    # wali line ke akhiri quote hatao; aam uddharan nahi.
    text = re.sub(r"(\bassert\b[^\n]*?),\s*'([^'\n]+)'",
                  r"\1, \2", text, flags=re.I)
    text = re.sub(r'(\bassert\b[^\n]*?),\s*"([^"\n]+)"',
                  r"\1, \2", text, flags=re.I)
    text = re.sub(r"(?m)^\s*[-*+]\s+(?=[A-Za-z]{2,})", "", text)
    text = re.sub(r"(?m)^\s*\(?([a-zA-Z])\)\s+", r"\1, ", text)
    text = re.sub(r"(?m)^\s*\(?((?:i{1,3}|iv|v|vi{1,3}|ix|x))\)\s+",
                  r"\1, ", text, flags=re.I)
    # Wahi suchi-marker line ke beech mein bhi bachta tha:
    # "Points: 1) pehla 2) dusra", "Options: (a) Delhi (b)
    # Mumbai", "kaaran: (i) pehla (ii) dusra", "A. Delhi B.
    # Mumbai" aur "Steps: 1. pehle 2. phir" mein bracket/dot
    # vaise ke vaise rehte the. Marker se pehle space/colon/
    # semicolon/comma aur baad mein akshar wala shabd ho tabhi
    # bracket/dot hata kar comma lagao, taaki Section 5(a)
    # (ank chipka), Formula (a+b), Point (2,3), f(x), (x=2),
    # decimal 90.5 aur saal 2026. wala vaakya na phanse.
    # Bracket ke andar wala joda (2,3)/(a, b) coordinate hai,
    # marker nahi — use guard se bachao. MCQ akshar sirf A-E
    # bade akshar mein, roman dot sirf
    # chhote akshar mein (i.e. wala roop dot chipka hone se
    # bachta hai).
    text = re.sub(r"(?m)(?:^|(?<=[\s:;,]))\((\d{1,2}|[a-zA-Z]|"
                  r"i{1,3}|iv|v|vi{1,3}|ix|x)\)\s+(?=[A-Za-z])",
                  r"\1, ", text)
    # Bracket ke andar wala akhiri chhota argument suchi-marker
    # ban jata tha: printf("%d", x) likho / foo(bar, x) hai mein
    # "x)" marker samajh kar band bracket comma ban jata tha
    # (purane guard sirf "(a, b)" jaise pehle-chhote-arg wale
    # roop bachate the). Marker se pehle usi line mein khula
    # bracket bacha ho to woh call/group ke andar hai, marker
    # nahi — use vaise hi chhod do. "Points: 1) pehla" jaise
    # asal marker ke pehle koi khula bracket nahi hota.
    def _marker_repl(match):
        line_start = text.rfind("\n", 0, match.start()) + 1
        prefix = text[line_start:match.start()]
        if prefix.count("(") > prefix.count(")"):
            return match.group(0)
        return match.group(1) + ", "
    text = re.sub(r"(?m)(?:^|(?<=[\s:;,]))(?<!\(\d,)(?<!\(\d\d,)(?<!\([A-Za-z],)(?<!\(\d, )(?<!\(\d\d, )(?<!\([A-Za-z], )(\d{1,2})\)\s+(?=[A-Za-z])",
                  _marker_repl, text)
    # P(A and B) / P(A or B) mein "B)" suchi-marker ban kar
    # "P(A and B, hai" jaisa toota roop banta tha; and/or ke
    # baad wala akshar-bracket marker nahi hai.
    text = re.sub(r"(?m)(?:^|(?<=[\s:;,]))(?<!\(\d,)(?<!\(\d\d,)(?<!\([A-Za-z],)(?<!\(\d, )(?<!\(\d\d, )(?<!\([A-Za-z], )(?<!\band )(?<!\bor )((?:i{1,3}|iv|v|vi{1,3}|ix|x))"
                  r"\)\s+(?=[A-Za-z])", _marker_repl, text,
                  flags=re.I)
    text = re.sub(r"(?m)(?:^|(?<=[\s:;,]))(?<!\(\d,)(?<!\(\d\d,)(?<!\([A-Za-z],)(?<!\(\d, )(?<!\(\d\d, )(?<!\([A-Za-z], )(?<!\band )(?<!\bor )([a-zA-Z])\)\s+(?=[A-Za-z])",
                  _marker_repl, text)
    text = re.sub(r"(?m)(?:^|(?<=[\s:;,]))(\d{1,2})\.\s+(?=[A-Za-z])",
                  r"\1, ", text)
    text = re.sub(r"(?m)(?:^|(?<=[\s:;,]))([A-E])\.\s+(?=[A-Za-z]{2,})",
                  r"\1, ", text)
    text = re.sub(r"(?m)(?:^|(?<=[\s:;,]))(?<!\(\d,)(?<!\(\d\d,)(?<!\([A-Za-z],)(?<!\(\d, )(?<!\(\d\d, )(?<!\([A-Za-z], )((?:i{1,3}|iv|v|vi{1,3}|ix|x))"
                  r"\.\s+(?=[A-Za-z]{2,})", r"\1, ", text)
    # Pehchan wale number ank-ank bolo: Mobile number
    # 9876543210, PIN code 222001, Roll number 210345 aur OTP
    # vaise ke vaise bachte the, awaaz inhe bada number (arab/
    # lakh) padh sakti hai, jabki professor inhe ank-ank bolta
    # hai. Sirf pehchan wale label (mobile/phone/PIN/OTP/roll/
    # registration/account/train aadi) ke saath wala lamba ank
    # badlo, taaki Population/Price/Total/Year/Room 101 jaise
    # aam ank na phansein. Hyphen wala phone (98765-43210)
    # range niyam se "se" ban jata tha, isliye ye niyam pehle
    # hai. Date wala roop (16-12-2026) nahi phansta.
    def _identifier_digits(match):
        label, sep, number = match.groups()
        if re.fullmatch(r"\d{1,2}[- ]\d{1,2}[- ]\d{4}", number):
            return match.group(0)
        # Roll/Train/PIN range (101-110, 12555-12556,
        # 222001-222002) ek number mein ghul jata tha aur
        # beech ka "se" gayab ho jata tha ("1 0 1 1 1 0").
        # Lambe hisse ank-ank "se" ke saath bolo; chhote
        # hisse (101-110) vaise hi chhodo, neeche wala range
        # niyam "101 se 110" bana dega. Mobile/account jaise
        # hyphen wala ek hi number hota hai, wo nahi phansta.
        range_match = re.fullmatch(
            r"(\d{3,18})\s*[-–]\s*(\d{3,18})", number)
        if range_match and re.search(
                r"roll|train|flight|bus|pin", label, re.I):
            first, second = range_match.groups()
            minimum = 4 if re.search(r"pin", label, re.I) else 5
            if len(first) < minimum and len(second) < minimum:
                return match.group(0)
            spoken = (" ".join(first) + " se "
                      + " ".join(second))
            return label + (": " if ":" in sep else " ") + spoken
        digits = re.sub(r"\D", "", number)
        low = label.lower()
        if re.search(r"pin|otp|verification", low):
            minimum = 4
        elif re.search(r"mobile|phone|contact|telephone|mob|ph",
                       low):
            minimum = 7
        else:
            minimum = 5
        if len(digits) < minimum:
            return match.group(0)
        spoken = " ".join(digits)
        if number.startswith("+"):
            spoken = "plus " + spoken
        return label + (": " if ":" in sep else " ") + spoken
    text = re.sub(
        r"\b((?:mobile|phone|contact|telephone|mob\.?|ph\.?)"
        r"(?:\s+(?:number|no\.?))?|pin\s*code|pincode|pin|otp|"
        r"verification\s+code|(?:roll|registration|enrollment|"
        r"enrolment|application|reference|serial|admission|"
        r"account|train|flight|bus|id)(?:\s+(?:number|no\.?))?)"
        r"(\s*[:=]?\s*)"
        r"(\+?\d{3,18}\s*[-–]\s*\d{3,18}"
        r"|\+?\d{2,5}(?:[ -]\d{2,5}){1,4}|\+?\d{4,18})"
        r"(?![\d%]|\.\d)",
        _identifier_digits, text, flags=re.I)
    # Bina bracket wala root chinh operand ke saath "of" ke
    # bina bolta tha: √16 "square root 16", ∛27, ∜16, √x,
    # √π, 2√3, √-1 mein minus bhi bachta tha, √{16} "square
    # root set 16" banta tha, aur square root of √16 dohra
    # "square root of square root 16" bolta tha — jabki
    # √(16)/sqrt16 mein "of" aata hai. Chipka operand (ank,
    # akela akshar, Greek akshar, chipka minus, brace wala
    # hissa) ho to poora "square/cube/fourth root of ..."
    # yahin banao; dohra shabd neeche wale niyam ek kar
    # denge. √ root 16, the √ symbol, √ akela, √ab, √x2,
    # √16th nahi phanste.
    _bare_root = {"√": "square root", "∛": "cube root",
                  "∜": "fourth root"}
    text = re.sub(
        r"(√|∛|∜)\s*\{([^{}]{1,60})\}",
        lambda m: " %s of %s%s " % (
            _bare_root[m.group(1)], m.group(2).strip(),
            " poora" if re.search(r"[-+*/^]", m.group(2))
            else ""), text)
    text = re.sub(
        r"(√|∛|∜)\s*(-?(?:\d[\d,]*(?:\.\d+)?"
        r"(?![0-9])(?!(?:st|nd|rd|th)\b)|[A-Za-z]\b"
        r"|[\u0370-\u03ff](?![\u0370-\u03ffA-Za-z])))",
        lambda m: " %s of %s " % (
            _bare_root[m.group(1)],
            ("minus " + m.group(2)[1:])
            if m.group(2).startswith("-") else m.group(2)),
        text)
    # Shabd ke saath wahi chinh dohra bolta tha: Copyright ©
    # "Copyright copyright", alpha α "alpha alpha", plus minus ±
    # aur square root √16 bhi dohre. Jahan shabd aur uska chinh
    # saath-saath hon (kisi bhi kram mein, bracket ke saath bhi)
    # wahan sirf ek rakho. Sum/integral/product mein chinh rakho
    # taaki neeche wali limit (∑_{i=1}^{n}) ki parsing na toote.
    # Akela chinh (© 2026, α particle) aur beech mein doosra shabd
    # wala roop (union A ∪ B, § 5 section) nahi phansta.
    # Degree Celsius/Fahrenheit aur mudra-ank ke saath shabd
    # dohra bolta tha (degree °C, 30°C degree, ₹500 rupees);
    # ye neeche wale joda-niyam se pehle saaf karo warna
    # "degree C" jaisa aadha roop bachta hai. micro µF mein
    # sirf µ rakho, neeche ikai-niyam use microfarad banayega.
    text = re.sub(r"\bdegree\s*°\s*C\b", "degree Celsius",
                  text, flags=re.I)
    text = re.sub(r"\bdegree\s*°\s*F\b", "degree Fahrenheit",
                  text, flags=re.I)
    text = re.sub(r"°\s*C\b\s*degree\b", " degree Celsius",
                  text, flags=re.I)
    text = re.sub(r"°\s*F\b\s*degree\b", " degree Fahrenheit",
                  text, flags=re.I)
    for _sign, _word in (("₹", "rupees"), ("$", "dollars"),
                         ("€", "euros"), ("£", "pounds"),
                         ("¥", "yen")):
        text = re.sub(re.escape(_sign) +
                      r"\s*(\d[\d,.]*)\s+" + _word + r"?\b",
                      r"\1 " + _word, text, flags=re.I)
    text = re.sub(r"\bmicro\s*µ(?=[A-Za-z])", "µ", text,
                  flags=re.I)
    _dup_pairs = [
        ("copyright", "©"), ("registered", "®"),
        ("trademark", "™"), ("section", "§"),
        ("paragraph", "¶"), ("warning", "⚠"),
        ("infinity", "∞"), (r"plus[- ]minus", "±"),
        (r"minus[- ]plus", "∓"), (r"approx(?:imately|\.)?", "≈"),
        ("square root", "√"), ("cube root", "∛"),
        ("union", "∪"), ("intersection", "∩"),
        ("subset", "⊂"), ("superset", "⊃"),
        ("empty set", "∅"), ("angle", "∠"),
        ("parallel", "∥"), ("perpendicular", "⊥"),
        ("proportional", "∝"), ("for all", "∀"),
        ("exists", "∃"), ("alpha", "α"), ("beta", "β"),
        ("gamma", "γ"), ("delta", "δ"), ("theta", "θ"),
        ("lambda", "λ"), ("sigma", "σ"), ("pi", "π"),
        ("mu", "μ"), ("omega", "Ω"), ("omega", "ω"),
        ("phi", "φ"), ("epsilon", "ε"), ("rho", "ρ"),
        ("tau", "τ"), ("eta", "η"), ("kappa", "κ"),
        ("nu", "ν"), ("xi", "ξ"), ("zeta", "ζ"),
        ("psi", "ψ"), ("chi", "χ"), ("iota", "ι"),
        ("omicron", "ο"), ("upsilon", "υ"), ("delta", "∆"),
        ("delta", "Δ"), ("triangle", "△"), ("circle", "○"),
        ("circle", "●"), ("square", "■"), ("square", "□"),
        ("diamond", "◆"), ("rectangle", "▭"),
        ("right angle", "∟"), ("diameter", "⌀"),
        ("sahi", "✓"), ("sahi", "✔"), ("galat", "✗"),
        ("galat", "✘"), ("star", "★"),
        (r"not equal(?: to)?", "≠"),
        (r"less than or equal(?: to)?", "≤"),
        (r"greater than or equal(?: to)?", "≥"),
        ("therefore", "∴"), ("because", "∵"),
        ("since", "∵"), ("element of", "∈"),
        ("belongs to", "∈"), ("element", "∈"),
        (r"does not belong(?: to)?", "∉"),
        ("not in", "∉"), ("degree", "°"),
        ("percent", "%"), (r"rupees?", "₹"),
        (r"dollars?", "$"), (r"euros?", "€"),
        (r"pounds?", "£"), ("yen", "¥"),
        ("double dagger", "‡"),
        ("dagger", "†"), (r"if and only if", "⇔"),
        ("iff", "⇔"), ("there exists", "∃"),
        ("not", "¬"), ("and", "∧"), ("or", "∨"),
        ("xor", "⊕"), ("tensor", "⊗"),
        ("partial", "∂"), ("micro", "µ"),
        ("ohm", "Ω"), ("nabla", "∇"), ("del", "∇"),
        ("arrow", "→"),
    ]
    for _word, _symbol in _dup_pairs:
        # Greek chhota akshar re.I mein bade se bhi milta
        # hai: "sigma Σ_{i=1}^n" mein Σ summation operator
        # hai, dohra shabd nahi — use hatane se limit toot
        # kar "sigma i barabar 1 power n" banta tha. Limit
        # wala _/^ peeche ho to chinh mat hatao (pi Π bhi).
        _limit_guard = (r"(?!\s*[_^])"
                        if _symbol in "σπΩω" else
                        # square root √(x+1) mein chinh hatane
                        # se bracket-scope (poora) kho jata tha;
                        # chinh rakho, neeche root-scope use
                        # "square root of ... poora" banayega aur
                        # dohra shabd wahin saaf hoga.
                        r"(?!\s*\()" if _symbol in "√∛∜" else "")
        text = re.sub(r"\b(" + _word + r")\s*[:\-]?\s*\(?\s*" +
                      re.escape(_symbol) + r"\s*\)?" + _limit_guard,
                      r"\1 ", text, flags=re.I)
        # Ank ke turant baad chinh ho (30° degree, 50% percent)
        # to shabd ank se chipak na jaye, pehle space do.
        def _sym_word_repl(m, _t=text):
            _pre = (" " if m.start() > 0
                    and _t[m.start() - 1].isalnum() else "")
            return _pre + m.group(1) + " "
        text = re.sub(re.escape(_symbol) + r"\s*\(?\s*(" +
                      _word + r")\b\s*\)?",
                      _sym_word_repl, text, flags=re.I)
    # Akela root √ ke saath aur ∅ ke saath set/empty bhi dohra
    # bolta tha (√ root 16, ∅ set, set ∅, empty ∅); square
    # root √ aur empty set ∅ upar wale niyam se saaf ho chuke
    # hain, isliye bacha hua roop seedha poora shabd banao.
    text = re.sub(r"√\s*root\b", "square root ", text,
                  flags=re.I)
    text = re.sub(r"\broot\s*√(?!\s*\()", "square root ", text,
                  flags=re.I)
    # sqrt √x aur root ∛x/∜x bhi dohre bolte the; bracket
    # wala roop neeche scope-niyam ke baad saaf hota hai.
    text = re.sub(r"\bsqrt\s*√(?!\s*\()", "square root ", text,
                  flags=re.I)
    text = re.sub(r"\broot\s*∛(?!\s*\()", "cube root ", text,
                  flags=re.I)
    text = re.sub(r"\broot\s*∜(?!\s*\()", "fourth root ", text,
                  flags=re.I)
    text = re.sub(r"∅\s*set\b", "empty set ", text, flags=re.I)
    text = re.sub(r"\b(?:set|empty)\s*∅", "empty set ", text,
                  flags=re.I)
    # Set chinh ke baad operand, phir wahi shabd dohra bolta
    # tha: A ∪ B union hai "A union B union hai", A ⊂ B subset
    # hai, x ∈ A element hai. Beech mein operand ho to upar
    # wala joda-niyam nahi pakadta; chinh wala roop rakho,
    # peeche wala dohra shabd hatao. "union of C" jaisa aage
    # badhne wala roop nahi phansta.
    _set_op = r"([A-Za-z][A-Za-z0-9']*)"
    for _sym, _spoken, _dup in (
            ("∪", "union", "union"), ("⋃", "union", "union"),
            ("∩", "intersection", "intersection"),
            ("⋂", "intersection", "intersection"),
            ("⊂", "subset", "subset"),
            ("⊃", "superset", "superset"),
            ("⊆", "subset ya barabar", "subset"),
            ("⊇", "superset ya barabar", "superset")):
        text = re.sub(_set_op + r"\s*" + re.escape(_sym) +
                      r"\s*" + _set_op + r"\s+" + _dup +
                      r"\b(?!\s+of\b)",
                      r"\1 " + _spoken + r" \2", text,
                      flags=re.I)
    text = re.sub(_set_op + r"\s*∈\s*" + _set_op +
                  r"\s+belongs\s+karta\s+hai\b",
                  r"\1 belongs to \2 hai", text, flags=re.I)
    text = re.sub(_set_op + r"\s*∈\s*" + _set_op +
                  r"\s+(?:element|belongs)\b(?!\s+of\b)",
                  r"\1 belongs to \2", text, flags=re.I)
    text = re.sub(_set_op + r"\s*∉\s*" + _set_op +
                  r"\s+(?:element|belongs)\b(?!\s+of\b)",
                  r"\1 belongs nahi karta \2", text,
                  flags=re.I)
    # Line ki shuruaat wala label bhi dohra bolta tha:
    # union A ∪ B "union A union B", Union: A ∪ B mein
    # colon type ban jata tha, belongs x ∈ A aur implies
    # p ⇒ q bhi dohre. Sirf shuruaat/vaakya ke baad wala
    # label hatao; The union A ∪ B is a set aur union of
    # A and B is A ∪ B nahi phanste.
    for _label, _sym, _spoken in (
            ("union", "∪", "union"),
            ("intersection", "∩", "intersection"),
            ("subset", "⊂", "subset"),
            ("superset", "⊃", "superset"),
            ("belongs", "∈", "belongs to"),
            ("implies", "⇒", "implies")):
        text = re.sub(
            r"(^|(?<=[.;:]\s))" + _label + r"\s*:?\s*" +
            _set_op + r"\s*" + re.escape(_sym) + r"\s*" +
            _set_op,
            r"\1\2 " + _spoken + r" \3", text,
            flags=re.I | re.M)
    for _word, _symbol in (("sum", "∑"), ("integral", "∫"),
                           ("product", "∏")):
        # Limit chipki ho (∑_{i=1}) to beech mein space mat do,
        # warna neeche wali limit parsing toot jati hai.
        text = re.sub(r"\b" + _word + r"\s*[:\-]?\s*\(?\s*" +
                      re.escape(_symbol) + r"(?=[_^])",
                      _symbol, text, flags=re.I)
        text = re.sub(r"\b" + _word + r"\s*[:\-]?\s*\(?\s*" +
                      re.escape(_symbol) + r"\s*\)?",
                      _symbol + " ", text, flags=re.I)
        text = re.sub(re.escape(_symbol) + r"\s*\(?\s*" +
                      _word + r"\b\s*\)?",
                      _symbol + " ", text, flags=re.I)
    # Upar-neeche wala combination/permutation ^nC_r / ^10P_3
    # "power nC r" bolta tha (power niyam ^ pakad leta tha);
    # ye ganit wala roop hai, power se pehle n C r banao.
    # {}^nC_r mein {} khaali set nahi, sirf jagah hai.
    text = re.sub(r"(?:\{\s*\}\s*)?\^\s*(n|N|\d+)\s*([CP])"
                  r"\s*_\s*\{?\s*(r|k|R|K|\d+)\s*\}?",
                  r" \1 \2 \3 ", text)
    # Gole/bracket wale ank-akshar (① ⑩ ⑴ Ⓐ ⓐ) vaise ke vaise
    # bachte the, professor inhe chhod deta tha ya galat padhta
    # tha. Saade ank/akshar mein badlo taaki step/option number
    # saaf sune. Aam ank, ²/³ superscript aur ½ bhinna nahi
    # phanste kyunki sirf ye khaas chinh badalte hain.
    _circled = {"⓪": "0"}
    for _i in range(20):
        _circled[chr(0x2460 + _i)] = str(_i + 1)
        _circled[chr(0x2474 + _i)] = str(_i + 1)
    for _i in range(15):
        _circled[chr(0x3251 + _i)] = str(_i + 21)
        _circled[chr(0x32B1 + _i)] = str(_i + 36)
    for _i in range(26):
        _circled[chr(0x24B6 + _i)] = chr(ord("A") + _i)
        _circled[chr(0x24D0 + _i)] = chr(ord("a") + _i)
    text = "".join(_circled.get(_ch, _ch) for _ch in text)
    # Ank wali tareekh galat bolti thi: 2026-12-14 aur
    # 14-12-2026 vaise ke vaise bachte the (hyphen minus jaisa
    # sunta tha) aur 14/12/2026 "14 slash 12 slash 2026"
    # banta tha. Sirf poori tareekh (din, mahina, saal) pakdo
    # aur mahina shabdon mein bolo; Bharatiya kram din/mahina
    # hai, par doosra ank 12 se bada ho to mahina/din samjho
    # (12/14/2026). Din mahine ke hisaab se jaancho (31/02
    # tareekh nahi). Range 10-20, chapter 3-5, version 2.5.1,
    # IP 192.168.1.1, ratio 3:2, samay 10:30 aur bina-saal
    # 14/12 (bhinna ho sakta hai) nahi phanste.
    _month_name = ["", "January", "February", "March", "April",
                   "May", "June", "July", "August", "September",
                   "October", "November", "December"]
    def _date_word(day, month, year):
        day, month, year = int(day), int(month), int(year)
        if year < 100:
            year += 2000
        leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
        last = [31, 29 if leap else 28, 31, 30, 31, 30,
                31, 31, 30, 31, 30, 31][month - 1]
        if day > last:
            return None
        return "%d %s %d" % (day, _month_name[month], year)
    def _iso_date(match):
        word = _date_word(match.group(4), match.group(3),
                          match.group(1))
        return word if word else match.group(0)
    text = re.sub(r"(?<![\d.])((?:19|20)\d\d)([-/])"
                  r"(0?[1-9]|1[0-2])\2(0?[1-9]|[12]\d|3[01])"
                  r"(?!\d)(?!\.\d)",
                  _iso_date, text)
    def _dmy_date(match):
        first, second = int(match.group(1)), int(match.group(3))
        if first <= 12 < second:
            day, month = second, first
        else:
            day, month = first, second
        if month > 12:
            return match.group(0)
        word = _date_word(day, month, match.group(4))
        return word if word else match.group(0)
    text = re.sub(r"(?<![\d.])(0?[1-9]|[12]\d|3[01])([-/.])"
                  r"(0?[1-9]|[12]\d|3[01])\2((?:19|20)\d\d)"
                  r"(?!\d)(?!\.\d)",
                  _dmy_date, text)
    text = re.sub(r"(?<![\d.])(0?[1-9]|[12]\d|3[01])([-/])"
                  r"(0?[1-9]|[12]\d|3[01])\2(\d\d)(?!\d)",
                  _dmy_date, text)
    # Chemical formula galat bolte the: Ca(OH)2 vaise ka vaisa
    # bachta tha, SO4^2- "power 2-" banta tha, OH- ka minus
    # chipka rehta tha aur Na+ "Na plus" banta tha. Sirf wahi
    # token pakdo jo asal element chinhon se poora parse ho aur
    # jisme ank, bracket-group ya charge ho (ya jaana-maana
    # bina-ank formula ho: NaCl, HCl, NaOH). Element akshar-
    # akshar, bracket-group "whole ank", charge "ank plus/minus"
    # bolo. DNA/RNA (D, A element nahi), As/He/In jaise shabd,
    # x2, Vitamin D3, Section 5A nahi phanste.
    _elements = {
        "H", "He", "Li", "Be", "B", "C", "N", "O", "F", "Ne",
        "Na", "Mg", "Al", "Si", "P", "S", "Cl", "Ar", "K", "Ca",
        "Cr", "Mn", "Fe", "Co", "Ni", "Cu", "Zn", "Ag", "Sn",
        "I", "Ba", "Pt", "Au", "Hg", "Pb", "Br",
    }
    _known_formula = {"NaCl", "HCl", "NaOH", "KOH", "CaO", "MgO",
                      "ZnO", "CuO", "FeS", "KCl", "NaBr", "AgCl",
                      "NH3", "CH4"}
    def _formula_word(token, _after_digit=False):
        charge = ""
        body = token
        m = re.search(r"\^?(\d*)([+-])$", body)
        if m and (m.group(1) or "^" in body or
                  re.search(r"[A-Za-z0-9][+-]$", body)):
            charge = ((m.group(1) + " ") if m.group(1) else "") + (
                "plus" if m.group(2) == "+" else "minus")
            body = body[:m.start()]
        coeff = ""
        m = re.match(r"\d+", body)
        if m:
            coeff = m.group(0) + " "
            body = body[m.end():]
        if not body:
            return None
        # Akela C (5C charge, 5C2 combination) formula nahi
        # maana jata — use C hi rakho taaki neeche coulomb/
        # combination niyam lagein. Formula ke andar ank ke
        # baad wala C (H2CO3, 2CO2, Fe2Cl6) coulomb ban jata
        # tha, isliye use "see" likho; awaaz wahi rehti hai.
        _lone_c = bool(re.fullmatch(r"C\d*", body))
        _prev_digit = _after_digit or bool(coeff)
        parts = []
        i = 0
        while i < len(body):
            if body[i] == "(":
                j = body.find(")", i)
                if j < 0:
                    return None
                inner = _formula_word(body[i + 1:j],
                                      _prev_digit)
                if inner is None:
                    return None
                parts.append(inner)
                i = j + 1
                m = re.match(r"\d+", body[i:])
                if m:
                    parts.append("whole " + m.group(0))
                    i += m.end()
                    _prev_digit = True
                else:
                    _prev_digit = inner.split()[-1].isdigit()
                continue
            m = re.match(r"[A-Z][a-z]?", body[i:])
            if not m or m.group(0) not in _elements:
                return None
            # Ank ke baad wala H/S/N/K/F baad ke unit-niyam
            # henry/siemens/newton/kelvin/farad bana dete hain,
            # isliye in aksharon ko dhwani mein likho.
            _sound = {"H": "aitch", "S": "ess", "N": "en",
                      "K": "kay", "F": "eff"}
            if _prev_digit and not _lone_c:
                _sound["C"] = "see"
            parts.append(" ".join(
                _sound.get(ch, ch) for ch in m.group(0)))
            i += m.end()
            _prev_digit = False
            m = re.match(r"\d+", body[i:])
            if m:
                parts.append(m.group(0))
                i += m.end()
                _prev_digit = True
        if not parts:
            return None
        word = coeff + " ".join(parts)
        if charge:
            word += " " + charge
        return word
    def _formula_repl(match):
        token = match.group(0)
        # Ek bade akshar + bracket mein ek akshar probability/
        # function hai, formula nahi: P(B) "P B" aur P(C) "P C"
        # bolta tha kyunki B boron aur C carbon element hain,
        # isliye "of" gayab ho jata tha. Asal formula mein
        # bracket ke baad ank ya bahar do akshar hote hain
        # (Ca(OH)2, Al2(SO4)3) — ve nahi phanste.
        if re.fullmatch(r"[A-Z]\([A-Z]\d?\)", token):
            return token
        # MAC address ke hex jode formula nahi hain:
        # 00:1A:2B:3C:4D:5E mein 2B boron aur 3C carbon ban
        # kar MAC toot jata tha, phir neeche wala MAC niyam
        # use pakad hi nahi pata tha ("00 anupaat 1
        # ampere:2 B anupaat 3 C:4 D:5E"). Token ke turant
        # pehle/baad mein hex-joda + colon/hyphen ho to use
        # vaise hi chhod do; MAC niyam aage use poora
        # akshar-ank bolega. Aam formula H2O/CO2 ke aas-paas
        # aisa sandarbh nahi hota, ve nahi phanste.
        if re.search(r"[0-9A-Fa-f]{2}[:-]$",
                     match.string[:match.start()]) or \
                re.match(r"[:-][0-9A-Fa-f]{2}",
                         match.string[match.end():]):
            return token
        # CSS3/OS2 jaise tech sankshipt element chinhon se parse
        # hokar "C ess ess 3" ban jate the; ye formula nahi hain,
        # neeche acronym niyam inhe akshar-akshar bolega.
        if re.fullmatch(r"(?:DBMS|HTML|UPSC|CSE|CPU|CSS|SQL|"
                        r"IIT|SSC|API|URL|PDF|USB|SSD|HDD|DSA|"
                        r"OOP|ATM|OTP|GPS|LED|LCD|OS|AI|ML|JS|"
                        r"VR|AR|DNA|RNA|ATP|IPC|FIR|CBSE|ICSE|"
                        r"NCERT|UGC|AICTE|GST|IAS|IPS|BNS|HTTP|"
                        r"ES)\d+(?:\.\d+)?", token):
            return token
        if not (any(ch.isdigit() for ch in token) or
                "(" in token or token[-1] in "+-" or
                token in _known_formula):
            return token
        word = _formula_word(token)
        return word if word else token
    text = re.sub(
        r"(?<![A-Za-z0-9])\d*(?:[A-Z][a-z]?\d*|"
        r"\([A-Z][A-Za-z0-9]*\)\d*)+(?:\^\d*[+-]|[+-])?"
        r"(?![A-Za-z0-9])",
        _formula_repl, text)
    # Calculus notation galat bolta tha: d2y/dx2 "d2y by dx2",
    # d^2y/dx^2 "d power 2y by dx power 2", ∫₀¹ / ∫_0^1
    # "integral 0 power 1" aur Σ_{i=1}^{n} "sigma i barabar 1
    # power n" banta tha — limit ka "se ... tak" matlab kho jata
    # tha. LaTeX roop (\frac, \int, \sum) bhi vaise ke vaise
    # bachte the. Pehle LaTeX ko chinh mein badlo, phir unchi
    # derivative aur integral/sigma/product ki limit shabdon
    # mein bolo. dy/dx, d/dx, ∂f/∂x, bina-limit ∫ x dx, x_1,
    # a_n, x^2 nahi phanste.
    text = re.sub(r"\\frac\{([^{}]{1,40})\}\{([^{}]{1,40})\}",
                  r"\1 / \2", text)
    text = text.replace("\\int", "∫").replace("\\sum", "∑")
    text = text.replace("\\prod", "∏").replace("\\partial", "∂")
    def _deriv_word(num):
        return {"2": "square", "3": "cube"}.get(num, "power " + num)
    def _deriv_repl(match):
        word = _deriv_word(match.group(1))
        return "d %s %s by d %s %s" % (
            word, match.group(2), match.group(3), word)
    text = re.sub(r"\bd\^(\d+)\s*([A-Za-z])\s*/\s*d\s*([A-Za-z])\s*\^\1\b",
                  _deriv_repl, text)
    text = re.sub(r"\bd(\d)([A-Za-z])\s*/\s*d([A-Za-z])\1\b",
                  _deriv_repl, text)
    _sup_digit = {"²": "2", "³": "3", "⁴": "4"}
    text = re.sub(
        r"\bd([²³⁴])([A-Za-z])\s*/\s*d([A-Za-z])\1",
        lambda m: "d %s %s by d %s %s" % (
            _deriv_word(_sup_digit[m.group(1)]), m.group(2),
            m.group(3), _deriv_word(_sup_digit[m.group(1)])),
        text)
    text = re.sub(
        r"∂\^(\d+)\s*([A-Za-z])\s*/\s*∂\s*([A-Za-z])\s*\^\1",
        lambda m: "partial %s %s by partial %s %s" % (
            _deriv_word(m.group(1)), m.group(2),
            m.group(3), _deriv_word(m.group(1))),
        text)
    text = re.sub(
        r"\bd\^(\d+)\s*/\s*d\s*([A-Za-z])\s*\^\1\b",
        lambda m: "d %s by d %s %s" % (
            _deriv_word(m.group(1)), m.group(2),
            _deriv_word(m.group(1))),
        text)
    _limit_name = {"∫": "integral", "∮": "contour integral",
                   "∑": "summation", "Σ": "summation",
                   "∏": "product", "Π": "product",
                   "⋃": "union", "⋂": "intersection",
                   "⋁": "or", "⋀": "and", "∐": "coproduct",
                   "⨁": "direct sum", "⨂": "tensor product"}
    def _limit_repl(match):
        lower = match.group(2).replace("=", " barabar ")
        upper = match.group(3)
        tail = "," if match.group(1) not in "∫∮" else ""
        return "%s %s se %s tak%s" % (
            _limit_name[match.group(1)], lower, upper, tail)
    _sym = r"([∫∮∑Σ∏Π⋃⋂⋁⋀∐⨁⨂])"
    text = re.sub(_sym + r"_\{([^{}]{1,24})\}\^\{([^{}]{1,24})\}",
                  _limit_repl, text)
    text = re.sub(_sym + r"_\{([^{}]{1,24})\}\^([-+0-9A-Za-z∞π]{1,10})",
                  _limit_repl, text)
    text = re.sub(_sym + r"_([-+0-9A-Za-z∞π]{1,10})\^\{([^{}]{1,24})\}",
                  _limit_repl, text)
    text = re.sub(_sym + r"_([-+0-9A-Za-z∞π]{1,10})\^([-+0-9A-Za-z∞π]{1,10})",
                  _limit_repl, text)
    _sub_digit = str.maketrans("₀₁₂₃₄₅₆₇₈₉₋₊", "0123456789-+")
    _sup_digit2 = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")
    def _uni_limit_repl(match):
        lower = match.group(2).translate(_sub_digit)
        upper = match.group(3).translate(_sup_digit2)
        tail = "," if match.group(1) in "∑Σ∏Π" else ""
        return "%s %s se %s tak%s" % (
            _limit_name[match.group(1)], lower, upper, tail)
    text = re.sub(_sym + r"([₀₁₂₃₄₅₆₇₈₉₋₊]{1,6})([⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺]{1,6})",
                  _uni_limit_repl, text)
    # Shabd wale limit roop sum_{i=1}^{n} / prod_{k=1}^{n} /
    # int_0^1 chinh wale niyam se nahi pakde jaate the, "sum i
    # barabar 1 power n" banta tha. Unhi ko summation/product/
    # integral "se ... tak" bolo; aam shabd sum/int bina limit
    # ke nahi phanste. \infty bhi shabdon mein bolo.
    # Poore shabd integral_0^1 / summation_{i=1}^n /
    # product_i=1^n / union_{i=1}^n / intersection_i=1^n aur
    # bina-brace barabar wala sum_i=1^n bhi "power n" bolte
    # the — ve bhi wahi "se ... tak" bolo. integral calculus,
    # product of, union of, sum_total, integral_value, x_1^2
    # nahi phanste (limit ke dono sire chahiye).
    text = text.replace("\\infty", "infinity")
    _word_limit = {"sum": "summation", "prod": "product",
                   "int": "integral", "integral": "integral",
                   "summation": "summation",
                   "product": "product", "union": "union",
                   "intersection": "intersection",
                   "bigcup": "union", "bigcap": "intersection",
                   "bigvee": "or", "bigwedge": "and",
                   "coprod": "coproduct",
                   "bigoplus": "direct sum",
                   "bigotimes": "tensor product"}
    def _word_limit_repl(match):
        lower = match.group(2).replace("=", " barabar ")
        tail = "," if match.group(1) not in ("int", "integral") \
            else ""
        return "%s %s se %s tak%s" % (
            _word_limit[match.group(1)], lower,
            match.group(3), tail)
    _wl = (r"\b(integral|summation|intersection|product|union"
           r"|bigcup|bigcap|bigvee|bigwedge|coprod|bigoplus"
           r"|bigotimes|sum|prod|int)")
    _wl_lo = r"([-+0-9A-Za-z∞]{1,10}(?:=[-+0-9A-Za-z∞]{1,10})?)"
    text = re.sub(_wl + r"_\{([^{}]{1,24})\}\^\{([^{}]{1,24})\}",
                  _word_limit_repl, text)
    text = re.sub(_wl + r"_\{([^{}]{1,24})\}\^([-+0-9A-Za-z∞]{1,10})",
                  _word_limit_repl, text)
    text = re.sub(_wl + r"_" + _wl_lo + r"\^\{([^{}]{1,24})\}",
                  _word_limit_repl, text)
    text = re.sub(_wl + r"_" + _wl_lo + r"\^([-+0-9A-Za-z∞]{1,10})",
                  _word_limit_repl, text)
    # Bina-limit plain int f(x) dx / int x dx mein int vaise
    # ka vaisa aur dx chipka bachta tha, jabki integral f(x)
    # dx sahi bolta tha. Sirf aage function/akshar + d<akshar>
    # ho tabhi integral bolo; x: int, int(x) conversion, type
    # union int | str nahi phanste. p iff q mein iff bhi
    # vaise ka vaisa bachta tha — if and only if bolo;
    # diff/stiff/cliff shabd seema ki wajah se nahi phanste.
    # int sin x dx / int e^x dx / int 2x dx / int (x+1) dx /
    # int 1/x dx bhi vaise ke vaise bachte the; integrand ka
    # pakka ganit roop + d<akshar> ho tabhi integral bolo.
    text = re.sub(
        r"\bint\s+((?:(?:sin|cos|tan|sec|csc|cot|log|ln|exp)"
        r"\s+[A-Za-z]|[A-Za-z]\([^()]{0,24}\)"
        r"|[0-9]+[A-Za-z]|[A-Za-z]\^[A-Za-z0-9]"
        r"|\([^()]{1,24}\)|[0-9]+/[A-Za-z]|[A-Za-z])\s+)"
        r"d([a-z])\b",
        r"integral \1d \2", text)
    text = re.sub(r"\biff\b", "if and only if", text)
    text = text.replace("∮", " contour integral ")
    # Limit bina wala Σx/Σf/Πx "sigma x / pi x" bolta tha,
    # jabki stats mein ye summation/product hai (mean = Σx/n,
    # Σf x / Σf). Chipka akshar (Σxy bhi) ya space ke baad
    # akela akshar/subscript hi pakdo; "Σ hai capital sigma"
    # aur limit wala Σ_{i=1}^{n} (upar ban chuka) nahi phanste.
    for _op_sym, _op_word in (("Σ", "summation"), ("Π", "product")):
        text = re.sub(_op_sym + r"([A-Za-z]{1,3}(?:_[A-Za-z0-9]+)?)"
                      r"(?![A-Za-z_])",
                      _op_word + r" of \1", text)
        text = re.sub(_op_sym + r"\s+([A-Za-z](?:_[A-Za-z0-9]+)?)"
                      r"(?![A-Za-z])",
                      _op_word + r" of \1", text)
    # Bracket ke baad wala unicode square/cube (a+b)²
    # "bracket a plus b guna square" bolta tha; ^2 roop mein
    # badlo taaki "ka square" wala niyam lage. a²/x³/Fe²⁺
    # bracket ke baad nahi hain, ve vaise hi rahenge.
    text = text.replace(")²", ")^2").replace(")³", ")^3")
    # (sin x)^2 / (cos theta)^3 mein bracket vaise ka vaisa
    # bachta tha ("(sin x) square"); trig/log ke bracket-power
    # ko "sin x ka square" bolo. (x+1)^2 wala aam bracket
    # roop neeche ke niyam se banta hai, woh nahi phansta.
    text = re.sub(r"\(\s*(sin|cos|tan|sec|csc|cot|log|ln)\s+"
                  r"([A-Za-z0-9θ]+)\s*\)\^2\b",
                  r"\1 \2 ka square", text, flags=re.I)
    text = re.sub(r"\(\s*(sin|cos|tan|sec|csc|cot|log|ln)\s+"
                  r"([A-Za-z0-9θ]+)\s*\)\^3\b",
                  r"\1 \2 ka cube", text, flags=re.I)
    # Vector ke angle bracket galat bolte the: v = <1, 2, 3>
    # "chhota hai 1, 2, 3 bada hai" aur ⟨u, v⟩ ke bracket
    # gayab hokar sirf "u, v" bachta tha. Sirf pakke sandarbh
    # pakdo: barabar ke baad, vector/point shabd ke baad, ya
    # inner product ke saath. x < 2, y > 3, List<Integer> aur
    # Map<String, Integer> nahi phanste.
    _vec_comp = r"(-?[\w.]+(?:\s*,\s*-?[\w.]+)+)"
    text = re.sub(r"(?:inner product\s*)?⟨\s*" + _vec_comp + r"\s*⟩",
                  r"inner product of \1", text, flags=re.I)
    text = re.sub(r"<\s*" + _vec_comp + r"\s*>\s+inner product\b",
                  r"inner product of \1", text, flags=re.I)
    text = re.sub(r"\bpoint\s+<\s*" + _vec_comp + r"\s*>",
                  r"point \1", text, flags=re.I)
    text = re.sub(r"\bvector\s+(?:([A-Za-z])\s*=\s*)?<\s*"
                  + _vec_comp + r"\s*>",
                  lambda m: "vector " + ((m.group(1) + " = ")
                                         if m.group(1) else "")
                  + m.group(2), text, flags=re.I)
    text = re.sub(r"=\s*<\s*" + _vec_comp + r"\s*>",
                  r"= vector \1", text)
    # Pehle darje ka derivative dy/dx "dy by dx", dv/dt
    # "dv by dt" aur dr/dt "Doctor by dt" bolta tha — d aur
    # variable chipke rehte the. Upar unchi derivative
    # (d2y/dx2) pehle hi banti hai; ab dy/dx, dθ/dt aur
    # d/dx ko "d y by d x" / "d by d x" bolo. Shabd ki
    # seema lazmi hai taaki and/or, ad/bd, 3d/2d aur akela
    # dx na phansein; ∂f/∂x pehle se sahi hai.
    text = re.sub(
        r"\bd([A-Za-zθφωλμ])\s*/\s*d([A-Za-zθφωλμ])"
        r"(?![A-Za-z])",
        r"d \1 by d \2", text)
    text = re.sub(r"\bd\s*/\s*d([A-Za-zθφωλμ])(?![A-Za-z])",
                  r"d by d \1", text)
    # Vector calculus aur inverse/composition notation
    # galat bolte the: ∇f "nabla f", ∇·F "nabla dot F",
    # ∇×F "nabla guna F", ∇²f "nabla square f",
    # f⁻¹(x) "f power minus 1 (x)", f^-1(x) "inverse f (x)"
    # bracket samet, (g∘f)(x) "subshell mein ..." aur
    # △ABC ~ △DEF mein similarity ka ~ gayab bolta tha.
    # Operand sirf akela akshar/Greek pakdo taaki akela ∇
    # ("∇ ko del kehte hain") nabla hi rahe; shabd roop
    # grad/div/curl bhi sirf akela akshar operand par
    # (curl https://..., <div>, graduation nahi phanste).
    _vec_op = r"([A-Za-z\u0370-\u03ff])(?![A-Za-z\u0370-\u03ff])"
    text = re.sub(r"∇\s*(?:²|\^\s*(?:\{\s*2\s*\}|2(?![0-9])))\s*"
                  + _vec_op, r"Laplacian of \1", text)
    text = re.sub(r"∇\s*[·.]\s*" + _vec_op,
                  r"divergence of \1", text)
    text = re.sub(r"∇\s*(?:×|x(?=\s+[A-Z]))\s*" + _vec_op,
                  r"curl of \1", text)
    text = re.sub(r"∇\s*" + _vec_op, r"gradient of \1", text)
    text = re.sub(r"\bgrad\s+([a-z\u0370-\u03ff])"
                  r"(?![A-Za-z\u0370-\u03ff])",
                  r"gradient of \1", text)
    text = re.sub(r"\bdiv\s+([A-Z])(?![A-Za-z])",
                  r"divergence of \1", text)
    text = re.sub(r"\bcurl\s+([A-Z])(?![A-Za-z])",
                  r"curl of \1", text)
    # Pehle se wahi shabd likha ho to dohra mat bolo:
    # "Laplacian ∇²f" -> "Laplacian Laplacian of f" na bane.
    text = re.sub(r"\b(gradient|divergence|curl|Laplacian)\s+\1 of\b",
                  r"\1 of", text, flags=re.I)
    def _inv_func_repl(m):
        arg = m.group(2).strip()
        return "%s inverse of %s%s" % (
            m.group(1), arg,
            " poora" if re.search(r"[-+*/^]", arg) else "")
    text = re.sub(r"\b([fgh])\s*(?:⁻¹|\^\s*(?:\{\s*-1\s*\}|-1))"
                  r"\s*\(([^()]{1,30})\)", _inv_func_repl, text)
    text = re.sub(r"\b([fgh])⁻¹(?![0-9])", r"\1 inverse", text)
    def _comp_repl(m):
        arg = m.group(3).strip()
        return "%s composition %s of %s%s" % (
            m.group(1), m.group(2), arg,
            " poora" if re.search(r"[-+*/^]", arg) else "")
    text = re.sub(r"\(\s*([A-Za-z])\s*∘\s*([A-Za-z])\s*\)"
                  r"\s*\(([^()]{1,30})\)", _comp_repl, text)
    text = re.sub(r"\b([A-Za-z])\s*∘\s*([A-Za-z])"
                  r"\s+composition\b",
                  r"\1 composition \2", text, flags=re.I)
    # Similarity aur parallel/perpendicular/congruent mein
    # sambandh wala shabd gayab tha: △ABC ~ △DEF sirf do
    # triangle bolta tha, AB ∥ CD "AB parallel CD".
    text = re.sub(r"(△\s*[A-Z]{1,3})\s*[~∼]\s*(△\s*[A-Z]{1,3})",
                  r"\1 similar to \2", text)
    text = re.sub(
        r"(?<![A-Za-z0-9])([A-Za-z]{1,3}\d?)\s*(∥|⊥|≅)\s*"
        r"([A-Za-z]{1,3}\d?)(?![A-Za-z0-9])",
        lambda m: "%s %s to %s" % (
            m.group(1),
            {"∥": "parallel", "⊥": "perpendicular",
             "≅": "congruent"}[m.group(2)], m.group(3)), text)
    # Norm, inverse trig aur limit notation galat bolte the:
    # ||v|| "ya mod v ya", ||x - y|| "or x minus y or",
    # sin^-1 x "sin power -1 x" aur lim x->0 "lim x se 0"
    # banta tha. Norm sirf chipka hua ||...|| pakdo (andar
    # kinare par space nahi, pehle operand nahi) taaki spaced
    # logical a || b || c na phanse; inverse sirf trig naam
    # ya f/g/h ke baad bracket wala roop, x^-1 aur e^-x power
    # hi rahen; limit sirf lim ke saath wala teer badle,
    # Delhi -> Mumbai aur ptr->data nahi phanste.
    text = re.sub(r"(?<![\w)\]])(?:\|\||‖)(\S(?:[^|‖]{0,38}?\S)?)"
                  r"(?:\|\||‖)(?:_\{?([A-Za-z0-9])\}?)?",
                  lambda m: " norm of " + m.group(1) +
                  (" poora" if re.search(r"[-+*/^]", m.group(1))
                   else "") +
                  ((" subscript " + m.group(2)) if m.group(2) else ""),
                  text)
    # Band-scope wale ganit roop: √(x+1) + 2 "square root
    # bracket x plus 1 plus 2", ⌊x+1⌋ + 2 "floor x plus 1
    # plus 2", |x+1| + 2 "mod x plus 1 plus 2" bolta tha —
    # sunne wale ko pata hi nahi chalta root/floor/mod kahan
    # khatm hua aur bahar wala +2 andar hai ya bahar.
    # √(c) mein bracket bach bhi jata tha aur nested
    # √((x2-x1)^2 + (y2-y1)^2) ke bracket vaise ke vaise
    # rehte the. Ab balanced bracket scan karke: andar
    # operator ho to aakhir mein "poora" bolkar scope band
    # karo, akela ank/akshar ho to sirf "of" (√(c) ->
    # square root of c). Floor/ceiling chinh aur
    # floor()/ceil()/abs() function roop bhi yahi niyam.
    # Mod sirf ganit-roop andar (operator wala chhota
    # operand) pakdo; table wali | Name | Age |, bitwise
    # a | b, pipe ls | grep nahi phanste.
    def _scope_words(inner):
        return " poora" if re.search(r"[-+*/^=<>()]", inner) else ""
    def _balanced(text, start, opener, closer):
        depth = 0
        for i in range(start, min(len(text), start + 120)):
            if text[i] == opener:
                depth += 1
            elif text[i] == closer:
                depth -= 1
                if depth == 0:
                    return i
        return -1
    def _root_scope(text):
        out, i = [], 0
        names = {"√": "square root", "∛": "cube root",
                 "∜": "fourth root"}
        while i < len(text):
            m = re.match(r"(√|∛|∜)\s*\(", text[i:])
            if m:
                open_at = i + m.end() - 1
                close_at = _balanced(text, open_at, "(", ")")
                if close_at > open_at:
                    inner = text[open_at + 1:close_at].strip()
                    if inner:
                        out.append(" %s of %s%s " % (
                            names[m.group(1)], inner,
                            _scope_words(inner)))
                        i = close_at + 1
                        continue
            out.append(text[i]); i += 1
        return "".join(out)
    text = _root_scope(text)
    def _pair_scope(text, opener, closer, name):
        out, i = [], 0
        while i < len(text):
            if text[i] == opener:
                close_at = _balanced(text, i, opener, closer)
                if close_at > i:
                    inner = text[i + 1:close_at].strip()
                    if inner and len(inner) <= 60:
                        out.append(" %s of %s%s " % (
                            name, inner, _scope_words(inner)))
                        i = close_at + 1
                        continue
            out.append(text[i]); i += 1
        return "".join(out)
    text = _pair_scope(text, "⌊", "⌋", "floor")
    text = _pair_scope(text, "⌈", "⌉", "ceiling")
    def _func_scope(text):
        out, i = [], 0
        names = {"floor": "floor", "ceil": "ceiling",
                 "ceiling": "ceiling", "abs": "absolute value"}
        while i < len(text):
            m = re.match(r"\b(floor|ceil|ceiling|abs)\s*\(",
                         text[i:])
            if m and (i == 0 or not (text[i - 1].isalnum()
                                     or text[i - 1] == "_")):
                open_at = i + m.end() - 1
                close_at = _balanced(text, open_at, "(", ")")
                if close_at > open_at:
                    inner = text[open_at + 1:close_at].strip()
                    if inner and _scope_words(inner):
                        out.append(" %s of %s poora " % (
                            names[m.group(1)], inner))
                        i = close_at + 1
                        continue
            out.append(text[i]); i += 1
        return "".join(out)
    text = _func_scope(text)
    # Shabd ke saath wahi chinh ho to dohra bolta tha:
    # norm ||v|| "norm norm of v", norm of ||v||, floor
    # ⌊x⌋, ceiling ⌈x⌉, ceil ⌈x⌉, square root √(x+1)
    # sab dohre. Upar chinh shabdon mein badal chuka hai,
    # isliye dohra shabd yahin ek karo; akela ||v||/⌊x⌋/
    # √(x+1) aur norm of v/floor of x nahi phanste.
    text = re.sub(
        r"\b(norm|floor|ceiling|square root|cube root|"
        r"fourth root)\s+(?:of\s+)?\1\s+of\b",
        r"\1 of", text, flags=re.I)
    text = re.sub(r"\bceil\s+(?:of\s+)?ceiling\s+of\b",
                  "ceiling of", text, flags=re.I)
    # Akela root/sqrt bracket wale chinh ke saath bhi dohra
    # bolta tha: root √(x+1) "root square root of...",
    # sqrt √x, root ∛(x+1) "root cube root of...". Poora
    # root-naam rakho, pehla chhota shabd hatao; root of x
    # aur sqrt x nahi phanste.
    text = re.sub(
        r"\b(?:root|sqrt)\s+(?:of\s+)?"
        r"(square root|cube root|fourth root)\b",
        r"\1", text, flags=re.I)
    text = re.sub(
        r"(?<![\w\)\]\|])\|\s*(-?[A-Za-z0-9]{1,3}"
        r"(?:\s*[-+*/^]\s*-?[A-Za-z0-9]{1,3})+)\s*\|"
        r"(?![\w\|])", r" mod \1 poora ", text)
    text = re.sub(r"\bpoora\s*-\s*(?=\d)", "poora minus ", text)
    # Chipka guna aur derivative ka bracket-scope galat
    # bolte the: P(x)y "P of xy" (y chipka, guna gayab),
    # f(x)g(x) "f of xg of x", sin(x)cos(x) "sin of xcos
    # of x", 2f(x)/3sin(x) bracket samet vaise ke vaise,
    # xf(x) "xf of x", f(t)dt "f of tdt" aur d/dx (x^2+3x)
    # "d by d x guna bracket x square plus 3x" (scope ka
    # ant gayab, d/dx (sin x) mein bracket bachta tha).
    # Bracket abhi asal roop mein hai, isliye yahin guna
    # jodo — baad mein P(x)y aur P(xy) ek jaise ban jaate
    # hain. Sirf ganit-roop andar wala bracket pakdo;
    # P(xy), asin(x), blog(x), print(x), Section 5(a),
    # student(s), f(x)hai jaise prose/code nahi phanste.
    _func_names = {"sin", "cos", "tan", "sec", "csc", "cot",
                   "sinh", "cosh", "tanh", "log", "ln", "exp",
                   "sqrt", "floor", "ceil", "abs"}

    def _math_inner(inner):
        if not inner or len(inner) > 80:
            return False
        if not re.fullmatch(
                r"[A-Za-z0-9\s+\-*/^().,θφωλμπ∞_']+", inner):
            return False
        return all(len(w) == 1 or w.lower() in _func_names
                   or w.lower() in ("pi", "infinity", "lim")
                   for w in re.findall(r"[A-Za-z]+", inner))

    def _deriv_scope(text):
        pats = [
            (re.compile(r"\bd by d ([A-Za-zθφωλμ])\s*[\(\[]"),
             lambda m: "d by d " + m.group(1)),
            (re.compile(r"\bd (square|cube) by d ([A-Za-z]) \1\s*[\(\[]"),
             lambda m: "d %s by d %s %s" % (
                 m.group(1), m.group(2), m.group(1))),
            (re.compile(r"∂\s*/\s*∂\s*([A-Za-zθφ])\s*[\(\[]"),
             lambda m: "partial by partial " + m.group(1)),
            (re.compile(r"\bpartial (square|cube) by partial "
                        r"([A-Za-z]) \1\s*[\(\[]"),
             lambda m: "partial %s by partial %s %s" % (
                 m.group(1), m.group(2), m.group(1))),
        ]
        out, i = [], 0
        while i < len(text):
            done = False
            for pat, fmt in pats:
                m = pat.match(text, i)
                if not m:
                    continue
                open_at = m.end() - 1
                _closer = ")" if text[open_at] == "(" else "]"
                close_at = _balanced(text, open_at,
                                     text[open_at], _closer)
                if close_at <= open_at:
                    continue
                inner = text[open_at + 1:close_at].strip()
                if not _math_inner(inner):
                    continue
                out.append(" %s bracket %s%s " % (
                    fmt(m), inner, _scope_words(inner)))
                i = close_at + 1
                done = True
                break
            if not done:
                out.append(text[i])
                i += 1
        return "".join(out)

    text = _deriv_scope(text)
    # Coefficient chipka function: 2f(x), 3sin(x), 2sin x,
    # xf(x), ysin(x) mein guna jodo. asin/acos/atan (inverse
    # trig), blog, if(x) code aur of(x) prose nahi phanste.
    text = re.sub(
        r"(?<=\d)(?=(?:sinh|cosh|tanh|sin|cos|tan|sec|csc|cot|"
        r"log|exp|sqrt)(?=[\s(])|ln(?=[\s(\d]))",
        " guna ", text, flags=re.I)
    text = re.sub(r"(?<=\d)(?=[A-Za-z]\()", " guna ", text)

    def _letter_coef(m):
        letter, name = m.group(1), m.group(2)
        if letter == "a" and name.lower() in (
                "sin", "cos", "tan", "sec", "csc", "cot"):
            return m.group(0)
        if letter == "b" and name.lower() == "log":
            return m.group(0)
        return letter + " guna " + name

    text = re.sub(
        r"(?<![A-Za-z])([a-z])"
        r"(sinh|cosh|tanh|sin|cos|tan|sec|csc|cot|log|ln|exp|"
        r"sqrt)(?=\()",
        _letter_coef, text)
    text = re.sub(
        r"(?<![A-Za-z])([a-z])([fgh])(?=\()",
        lambda m: m.group(0) if (m.group(1), m.group(2)) in (
            ("o", "f"), ("i", "f"))
        else m.group(1) + " guna " + m.group(2), text)

    def _juxta_guna(text):
        out, i = [], 0
        while i < len(text):
            if (text[i] == ")" and i + 1 < len(text)
                    and (text[i + 1].isalnum()
                         or text[i + 1] == "(")):
                depth, open_at = 0, -1
                for j in range(i, -1, -1):
                    if text[j] == ")":
                        depth += 1
                    elif text[j] == "(":
                        depth -= 1
                        if depth == 0:
                            open_at = j
                            break
                if open_at >= 0:
                    inner = text[open_at + 1:i].strip()
                    name_m = re.search(
                        r"([A-Za-z\u0370-\u03ff]+)$",
                        text[:open_at])
                    name = name_m.group(1) if name_m else ""
                    is_func = (len(name) == 1
                               or name.lower() in _func_names)
                    is_group = bool(
                        re.search(r"[-+*/^]", inner))
                    is_wrapped = bool(re.fullmatch(
                        r"[A-Za-z]\([^()]*\)", inner))
                    follow_ok = True
                    word_m = re.match(r"[A-Za-z]+", text[i + 1:])
                    if word_m:
                        word = word_m.group(0)
                        if (len(word) > 2
                                and word.lower()
                                not in _func_names):
                            follow_ok = False
                    if (_math_inner(inner)
                            and (is_func or is_group
                                 or is_wrapped)):
                        # f(x)hai / sin(x)mein jaise chipke
                        # Hindi shabd par guna nahi, sirf
                        # space do taaki "xhai" na bole.
                        if word_m and word_m.group(0).lower() in (
                                "hai", "hain", "hota", "hoti",
                                "mein", "ko", "ka", "ki", "ke",
                                "se", "par", "aur", "ya"):
                            out.append(") ")
                            i += 1
                            continue
                        if follow_ok:
                            out.append(") guna ")
                            i += 1
                            continue
            out.append(text[i])
            i += 1
        return "".join(out)

    text = _juxta_guna(text)
    # f(t)dt / g(x)dx mein differential bhi alag bolo:
    # "guna dt" ki jagah "guna d t" (integral wala dx
    # pehle se "d x" banta hai).
    text = re.sub(r"\bguna d([a-z])(?![A-Za-z])",
                  r"guna d \1", text)
    # Bracket-bhinn ka scope-ant gayab tha: (a+b)/(c+d)
    # "bracket a plus b by bracket c plus d", 1/(1+x)+2
    # mein +2 andar lagta tha, (y2-y1)/(x2-x1) aur
    # (distance)/(time) ke bracket vaise ke vaise bachte
    # the, P(A)/P(B) mein dusra "P B" (of gayab) banta tha.
    # Bracket asal roop mein hai, yahin balanced scan se:
    # operator wala hissa "bracket ... poora", akela
    # ank/akshar/shabd vaise hi; function-call bracket
    # (f(x)/(x-1) ka (x)) numerator nahi, wahan slash ke
    # baad wala denominator hi band karo. Section (a)/(b)
    # jaise bina-operator wale jode, coordinate aur
    # path/date nahi phanste; shabd/shabd sirf barabar ke
    # baad wale formula mein.
    _frac_words = _func_names | {
        "square", "cube", "root", "of", "poora", "plus",
        "minus", "guna", "by", "pi", "infinity", "lim",
        "mod", "bracket", "ka", "theta", "phi", "lambda",
        "mu", "sigma", "alpha", "beta", "gamma", "delta",
        "omega"}

    def _frac_ok(inner):
        if not inner or len(inner) > 80 or "," in inner:
            return False
        if not re.fullmatch(
                r"[A-Za-z0-9\s+\-*/^().θφωλμπ∞_'!±]+", inner):
            return False
        return all(len(w) <= 2 or w.lower() in _frac_words
                   for w in re.findall(r"[A-Za-z]+", inner))

    def _frac_side(inner):
        inner = inner.strip()
        has_op = bool(re.search(r"[-+*/^±]", inner))
        # slope wala subscript joda y2-y1: "y 2 minus y 1"
        # bolo, warna y2 "y square" ban jata hai.
        inner = re.sub(
            r"([A-Za-z])(\d)\s*-\s*\1(\d)",
            r"\1 \2 minus \1 \3", inner)
        if inner.endswith("!"):
            inner = inner[:-1] + " factorial"
        if has_op:
            return "bracket %s%s" % (
                inner,
                "" if inner.endswith("poora") else " poora")
        return inner

    def _frac_scope(text):
        out, i = [], 0
        while i < len(text):
            if text[i] == "(" and not (
                    i > 0 and (text[i - 1].isalnum()
                               or text[i - 1] == "_")):
                close_at = _balanced(text, i, "(", ")")
                if close_at > i:
                    inner = text[i + 1:close_at].strip()
                    j = close_at + 1
                    while j < len(text) and text[j] == " ":
                        j += 1
                    if (j < len(text) and text[j] == "/"
                            and text[j:j + 2] != "//"):
                        k = j + 1
                        while k < len(text) and text[k] == " ":
                            k += 1
                        if k < len(text) and text[k] == "(":
                            close2 = _balanced(text, k, "(", ")")
                            if close2 > k:
                                inner2 = text[k + 1:close2].strip()
                                both_words = (
                                    re.fullmatch(r"[A-Za-z]{3,}",
                                                 inner)
                                    and re.fullmatch(
                                        r"[A-Za-z]{3,}", inner2)
                                    and "=" in text[max(0, i - 40):i])
                                if both_words or (
                                        _frac_ok(inner)
                                        and _frac_ok(inner2)
                                        and re.search(
                                            r"[-+*/^±]",
                                            inner + inner2)):
                                    # (a+b)/(c+d)! mein ! denominator
                                    # bracket ka factorial hai, alag
                                    # chinh nahi; scope ke andar bolo.
                                    if (close2 + 1 < len(text)
                                            and text[close2 + 1]
                                            == "!"):
                                        out.append(
                                            " %s by bracket %s"
                                            " ka factorial " % (
                                                _frac_side(inner),
                                                inner2))
                                        i = close2 + 2
                                    else:
                                        out.append(" %s by %s " % (
                                            _frac_side(inner),
                                            _frac_side(inner2)))
                                        i = close2 + 1
                                    continue
                        else:
                            m = re.match(
                                r"[0-9]+(?:\.[0-9]+)?"
                                r"|[A-Za-zθφωλμπ](?![A-Za-z])",
                                text[k:])
                            func_inner = re.fullmatch(
                                r"(?:sin|cos|tan|sec|csc|cot|"
                                r"sinh|cosh|tanh|log|ln)\s+"
                                r"[A-Za-zθφωλμπ]", inner)
                            if m and _frac_ok(inner) and (
                                    re.search(r"[-+*/^±]", inner)
                                    or func_inner):
                                out.append(" %s by %s " % (
                                    _frac_side(inner),
                                    m.group(0)))
                                i = k + m.end()
                                continue
            if text[i] == "/" and text[i:i + 2] != "//":
                prev = text[:i].rstrip()
                if prev and (prev[-1].isalnum()
                             or prev[-1] in ")!%"):
                    k = i + 1
                    while k < len(text) and text[k] == " ":
                        k += 1
                    # P(A)/P(B): dusra P(B) yahan tak "P B"
                    # ban chuka hota hai (bracket pehle wala
                    # niyam hata deta hai), dono roop pakdo.
                    m = re.match(
                        r"([A-Z])\(([^()]{1,20})\)", text[k:])
                    if not m:
                        m = re.match(
                            r"([A-Z]) ([A-Z])(?![A-Za-z])",
                            text[k:])
                    if m and _frac_ok(m.group(2)):
                        out.append(" by %s of %s " % (
                            m.group(1), m.group(2).strip()))
                        i = k + m.end()
                        continue
                    if k < len(text) and text[k] == "(":
                        close_at = _balanced(text, k, "(", ")")
                        if close_at > k:
                            inner = text[k + 1:close_at].strip()
                            # n!/(n-r)! mein ! denominator ka
                            # factorial hai: "bracket n minus r
                            # poora !" galat tha, ka factorial
                            # bolo aur ! kha jao. 1/(n)! bhi.
                            if (close_at + 1 < len(text)
                                    and text[close_at + 1] == "!"
                                    and _frac_ok(inner)):
                                out.append(
                                    " by bracket %s"
                                    " ka factorial " % (inner,))
                                i = close_at + 2
                                continue
                            if (_frac_ok(inner) and re.search(
                                    r"[-+*/^±]", inner)):
                                out.append(" by %s " % (
                                    _frac_side(inner),))
                                i = close_at + 1
                                continue
                            # h/(mv) / a/(bc) / 1/(x) mein chhota
                            # denominator bracket samet bachta
                            # tha; ek akshar seedha, do akshar
                            # guna wala bracket poora bolo.
                            # Lambe shabd (folder) nahi phanste.
                            if (prev[-1].isalnum()
                                    and re.fullmatch(
                                        r"[A-Za-zθφωλμπ]",
                                        inner)):
                                out.append(" by %s " % (inner,))
                                i = close_at + 1
                                continue
                            if (prev[-1].isalnum()
                                    and re.fullmatch(
                                        r"[A-Za-z]{2}", inner)):
                                out.append(
                                    " by bracket %s %s poora "
                                    % (inner[0], inner[1]))
                                i = close_at + 1
                                continue
            out.append(text[i])
            i += 1
        return "".join(out)

    text = _frac_scope(text)
    # d/dx [(x+1)/(x-1)] mein andar wala aur derivative
    # wala "poora" saath aa jata tha; ek hi bolo.
    text = re.sub(r"\bpoora\s+poora\b", "poora", text)
    text = re.sub(r"\b(sin|cos|tan|sec|csc|cot|sinh|cosh|tanh)"
                  r"\s*\^\s*(?:\{\s*-1\s*\}|-1(?![0-9]))",
                  r"inverse \1", text, flags=re.I)
    text = re.sub(r"\b(sin|cos|tan|sec|csc|cot)⁻¹",
                  r"inverse \1", text, flags=re.I)
    text = re.sub(r"\b([fgh])\s*\^\s*(?:\{\s*-1\s*\}|-1)"
                  r"\s*(?=\()",
                  r"inverse \1 ", text)
    # limsup/liminf vaise ke vaise bachte the ("limsup n se
    # inf", LaTeX roop mein "backslash toinfinity") aur lim ka
    # target inf/infty/pi ek akshar pakad kar "tends to i, nf"
    # / "tends to p, i" bolta tha. limsup = limit superior,
    # liminf = limit inferior bolo, subscript wala tends bhi.
    def _lim_target(target):
        if target.endswith("+") and len(target) > 1 \
                and target[-2].isalnum():
            target = target[:-1] + " plus side"
        elif target.endswith("-") and len(target) > 1 \
                and target[-2].isalnum():
            target = target[:-1] + " minus side"
        for _short in ("infty", "inf"):
            target = re.sub(r"\b" + _short + r"\b",
                            "infinity", target)
        target = target.replace("\\pi", "pi")
        if target.startswith("+"):
            target = target[1:]
        return target
    def _limsup_repl(match):
        word = "limit superior" if match.group(1) == "sup" \
            else "limit inferior"
        if match.group(2):
            return "%s, %s tends to %s, " % (
                word, match.group(2),
                _lim_target(match.group(3)))
        return word + " "
    text = re.sub(
        r"\\?\blim\s*(sup|inf)(?![a-z])"
        r"(?:\s*_\{?\s*([A-Za-z])\s*"
        r"(?:->|→|\\to(?=infinity)|\\to\b)\s*"
        r"([+-]?(?:\\pi|infinity|infty|inf|∞|pi"
        r"|[0-9]+(?:\.[0-9]+)?|[A-Za-z])[+-]?)\s*\}?)?",
        _limsup_repl, text)
    def _lim_repl(match):
        return "limit, %s tends to %s, " % (
            match.group(1), _lim_target(match.group(2)))
    text = re.sub(r"\\?\blim\s*(?:_\{\s*)?([A-Za-z])\s*"
                  r"(?:->|→|\\to(?=infinity)|\\to\b)\s*"
                  r"([+-]?(?:\\pi|infinity|infty|inf|∞|pi"
                  r"|[0-9]+(?:\.[0-9]+)?|[A-Za-z])[+-]?)\s*\}?",
                  _lim_repl, text)
    # Upar wale chinh (hat/vector/bar) bole hi nahi jaate the:
    # x̂ / ŷ / v⃗ / AB̅ / x̄ (mean) / θ̂ mein combining chinh
    # vaise ka vaisa bachta tha, TTS use chhod deta tha. Sirf
    # akela akshar (ya AB jaisi do-bade-akshar jodi) pakdo,
    # taaki café / naïve jaise shabd na phansein; ā ē jaise
    # bhasha wale akshar chhue hi nahi.
    text = text.replace("ŷ", "y hat").replace("Ŷ", "Y hat")
    for _mark, _word in (("̂", "hat"), ("̃", "tilde"),
                         ("̇", "dot"), ("̈", "double dot")):
        text = re.sub(r"(?<![A-Za-z])([A-Za-z\u0370-\u03ff])"
                      + _mark + r"(?![A-Za-z])",
                      r"\1 " + _word, text)
    for _mark, _word in (("̄", "bar"), ("̅", "bar"),
                         ("⃗", "vector")):
        text = re.sub(r"(?<![A-Za-z])([A-Z]{1,2})" + _mark
                      + r"(?![A-Za-z])", r"\1 " + _word, text)
        text = re.sub(r"(?<![A-Za-z])([A-Za-z\u0370-\u03ff])"
                      + _mark + r"(?![A-Za-z])",
                      r"\1 " + _word, text)
    # Matrix aur log-base notation galat bolte the: A^T
    # "A power T", A^{-1} "A power -1", A^* mein star gayab
    # ("A power ..."), A^H "A power H", log₂ "log2" aur
    # log_{10} "log 10" (base gayab) banta tha. Transpose
    # sirf akela akshar ya bracket wala base pakdo, T ke
    # baad chhota akshar ho to shabd wala exponent samjho
    # (x^Total nahi phansta); inverse sirf bade akshar ya
    # bracket base par, x^-1 / e^-x power hi rahen; star
    # literal bolo taaki matlab na badle. floor(x)/ceil(x)
    # ke bracket bhi hatao, jaise sqrt ke hat-te hain.
    _mat_base = r"(?<![A-Za-z0-9])([A-Za-z]|\([^()]{1,24}\)" \
                r"|\[[^\[\]]{1,24}\])"
    text = re.sub(_mat_base + r"\s*\^\s*(?:\{\s*T\s*\}|T(?![a-z0-9]))",
                  r"\1 transpose ", text)
    text = re.sub(_mat_base + r"ᵀ(?![a-z0-9])",
                  r"\1 transpose ", text)
    text = re.sub(_mat_base + r"\s*\^\s*(?:\{\s*H\s*\}|H(?![a-z0-9]))",
                  r"\1 conjugate transpose ", text)
    text = re.sub(_mat_base + r"\s*\^\s*(?:\{\s*[†‡]\s*\}|[†‡])",
                  r"\1 conjugate transpose ", text)
    text = re.sub(_mat_base + r"\s*\^\s*(?:\{\s*\*\s*\}|\*(?![A-Za-z0-9]))",
                  r"\1 star ", text)
    _inv_base = r"(?<![A-Za-z0-9])([A-Z]|\([^()]{1,24}\)" \
                r"|\[[^\[\]]{1,24}\])"
    text = re.sub(_inv_base + r"\s*\^\s*(?:\{\s*-1\s*\}|-1(?![0-9]))",
                  r"\1 inverse ", text)
    text = re.sub(_inv_base + r"⁻¹(?![0-9])",
                  r"\1 inverse ", text)
    # Base ke baad space lazmi hai, warna bina bracket wala
    # log₂8 "log base 28", log₁₀100 "log base 10100" aur
    # logₐx "log base ax" chipka bolta tha (matlab hi badal
    # jata tha). Coefficient chipka ho (2log₃9) to bhi pakdo;
    # blog/catalog jaise shabd mein pehle akshar hai, wo
    # (?<![A-Za-z]) se nahi phanste.
    text = re.sub(r"(?<![A-Za-z])log_\{([A-Za-z0-9]{1,6})\}",
                  r" log base \1 ", text, flags=re.I)
    text = re.sub(r"(?<![A-Za-z])log_([A-Za-z])(?![A-Za-z0-9])",
                  r" log base \1 ", text, flags=re.I)
    _sub_map = str.maketrans("₀₁₂₃₄₅₆₇₈₉ₐₑₓₙ", "0123456789aexn")
    text = re.sub(r"(?<![A-Za-z])log([₀₁₂₃₄₅₆₇₈₉ₐₑₓₙ]{1,6})",
                  lambda m: " log base " +
                  m.group(1).translate(_sub_map) + " ",
                  text, flags=re.I)
    # Coefficient chipka saada log/ln (2log x, 3ln 2) bhi alag
    # karo, warna "2log" ek shabd bachta tha; baad wala ln
    # niyam phir use natural log bana deta hai.
    text = re.sub(r"(?<=\d)log(?=[\s(])", " log", text, flags=re.I)
    text = re.sub(r"(?<=\d)ln(?=[\s(\d])", " ln", text, flags=re.I)
    text = re.sub(r"\b(floor|ceil|round|sign)\(([^(),]{1,40})\)",
                  r"\1 of \2", text, flags=re.I)
    text = re.sub(r"\babs\(([^(),]{1,40})\)",
                  r"absolute value of \1", text, flags=re.I)
    # Set/number-theory notation galat bolte the: A \ B ka
    # backslash gayab ("A B"), A^c "A power c", a ≡ b (mod n)
    # "bilkul barabar", 5 | 10 "5 ya 10" aur gcd(12, 18) ke
    # bracket bachte the. Set-difference sirf bade akshar wale
    # set-naam par (path C:\Users, regex \d nahi phanste),
    # complement sirf bade base par chhota c (x^c power hi
    # rahe), congruence tabhi jab mod saath ho (pehchan
    # a ≡ b bilkul barabar hi rahe), divides sirf ank-ank
    # par aur table | 5 | 10 | nahi phanse.
    text = re.sub(r"(?<![A-Za-z])([A-Z])\s+\\\s+([A-Z])(?![A-Za-z])",
                  r"\1 minus \2", text)
    text = re.sub(r"(?<![A-Za-z:])([A-Z])\\([A-Z])(?![A-Za-z])",
                  r"\1 minus \2", text)
    text = re.sub(r"(?<![A-Za-z0-9])([A-Z])\s*\^\s*"
                  r"(?:\{\s*c\s*\}|c(?![A-Za-z0-9]))",
                  r"\1 complement ", text)
    text = re.sub(r"≡\s*([^\s()]{1,20})\s*\(?\s*mod\s+"
                  r"([^\s()]{1,20})\)?",
                  r"congruent to \1 mod \2", text)
    # Bitwise hisaab galat bolta tha: 12 & 10 = 8 "12 and 10",
    # 12 | 10 = 14 "12 divides 10" aur 12 ^ 10 = 6 "12 power
    # 10" banta tha. Jab barabar ke baad wala ank asal bitwise
    # natije se mile (aur ^ par power se na mile, 2 ^ 3 = 8
    # cube hi rahe) tabhi bitwise bolo; bina samikaran 3 | 12
    # divides aur Tom & Jerry and hi rahe. Chinh ka naam saath
    # ho to dohra mat bolo: "caret ^ symbol" sirf "caret
    # symbol", "operator |" mein pipe bolo.
    def _bitwise_eq(m):
        a, op, b, r = (int(m.group(1)), m.group(2),
                       int(m.group(3)), int(m.group(4)))
        got = {"&": a & b, "|": a | b, "^": a ^ b}[op]
        if got != r or (op == "^" and b <= 30 and a ** b == r):
            return m.group(0)
        name = {"&": "bitwise and", "|": "bitwise or",
                "^": "bitwise xor"}[op]
        return "%d %s %d = %d" % (a, name, b, r)
    text = re.sub(r"(?<![\d.])(\d{1,10})\s*([&|^])\s*"
                  r"(\d{1,10})\s*=(?!=)\s*(\d{1,10})(?![\d.])",
                  _bitwise_eq, text)
    # Naam wale operand par bhi bitwise galat bolta tha:
    # flags = a & b | c ^ d "a and b ya c power d", mask =
    # flags & READ "and", set1 ^ set2 "power" — student ko
    # operator hi galat samajh aata tha. Sirf code sandarbh
    # wali line (assignment/return/if-while colon/print/
    # assert) mein badlo; prose Ram & Shyam, Q&A, table
    # wala |, shell pipe aur ganit a^b/e^x nahi phanste.
    # ^ sirf dono taraf space ho tabhi xor (chipka a^b
    # ganit power hi rahe), type union int | str / x: int
    # | None mein | "ya" hi rahe.
    _bw_types = {"int", "str", "float", "bool", "None",
                 "list", "dict", "set", "tuple", "bytes"}
    _bw_names = {"&": "bitwise and", "|": "bitwise or",
                 "^": "bitwise xor"}

    def _bitwise_line(line):
        if not re.match(
                r"\s*(?:[A-Za-z_][\w.\[\]]*\s*"
                r"(?:[+\-*/%&|^]=|=(?!=))"
                r"|return\b|assert\b|print\s*\("
                r"|(?:if|while|elif)\b.*:\s*$)", line):
            return line

        def _bw_repl(m):
            left, op, right = m.group(1), m.group(2), m.group(3)
            if op == "|" and (left in _bw_types
                              or right in _bw_types):
                return m.group(0)
            return (left + " " + _bw_names[op] + " " + right)

        prev = None
        while prev != line:
            prev = line
            line = re.sub(
                r"([A-Za-z_]\w*|\d+|[)\]])\s*([&|])\s*"
                r"\(?\s*([A-Za-z_]\w*|\d+)",
                _bw_repl, line)
            line = re.sub(
                r"([A-Za-z_]\w*|\d+|[)\]])\s+(\^)\s+"
                r"\(?\s*([A-Za-z_]\w*|\d+)",
                _bw_repl, line)
        return line

    text = "\n".join(_bitwise_line(ln)
                     for ln in text.split("\n"))
    # Shell pipe/redirect galat bolta tha: ls | grep txt
    # "ls ya grep txt", ls > output.txt "ls bada hai
    # output", ls >> log "right shift", cat < input
    # "chhota hai", 2>&1 "2 bada hai and 1" — student ko
    # command ka matlab hi ulta samajh aata tha. Sirf
    # jaane-maane shell command wali line mein badlo:
    # pipe ke daayein bhi command ho aur baayein command
    # ya script ho; redirect ke liye line command se
    # shuru ho aur saath mein arg/flag, file-jaisa target
    # (dot/slash), >> ya fd wala roop ho. Prose Ram |
    # Shyam, cat is a pet | dog, a > b, x >> 2, table
    # wali pipe aur bitwise wala | nahi phanste.
    _shell_cmds = {
        "ls", "cat", "grep", "egrep", "fgrep", "wc", "ps",
        "echo", "printf", "git", "python", "python3", "pip",
        "pip3", "head", "tail", "sort", "uniq", "tr", "tee",
        "find", "xargs", "awk", "sed", "cut", "curl", "wget",
        "mkdir", "rmdir", "rm", "cp", "mv", "touch", "cd",
        "pwd", "chmod", "chown", "tar", "zip", "unzip",
        "npm", "npx", "node", "docker", "kubectl",
        "systemctl", "service", "ping", "ssh", "scp",
        "rsync", "df", "du", "free", "top", "htop", "kill",
        "history", "env", "printenv", "which", "man",
        "clear", "date", "whoami", "hostname", "uname",
        "read", "sh", "bash", "zsh", "java", "javac", "gcc",
        "g++", "make", "cargo", "go", "php", "ruby", "perl",
        "mysql", "psql", "sqlite3", "redis-cli", "ffmpeg",
        "convert", "jq", "less", "more", "diff", "cmp",
        "ln", "stat", "file", "basename", "dirname",
        "realpath", "sleep", "watch", "crontab", "apt",
        "apt-get", "yum", "dnf", "brew", "vim", "nano",
        "code", "export", "source", "alias", "jobs", "fg",
        "bg", "id", "groups", "uptime", "netstat", "ss",
        "ip", "ifconfig", "traceroute", "nslookup", "dig",
        "host", "openssl", "base64", "md5sum", "sha256sum",
        "rev", "tac", "nl", "fold", "paste", "join", "comm",
        "expand", "unexpand", "column", "printf",
        "nohup", "exit", "test", "wait", "pkill", "killall",
        "exec", "trap", "eval", "getopts", "mapfile",
        "readarray", "pushd", "popd", "dirs", "shopt",
        "ulimit", "disown", "builtin", "command", "type",
        "hash", "bind", "let", "logout", "suspend",
        "enable", "times", "shift", "umask", "set",
        "complete", "compgen", "fc", "help", "unalias",
    }
    _shell_strong = _shell_cmds - {
        "cat", "sort", "find", "head", "tail", "history",
        "env", "read", "date", "clear", "top", "free",
        "jobs", "file", "host", "code", "go", "id", "ss",
        "ip", "diff", "more", "less", "watch", "sleep",
        "service", "make", "column", "join", "comm",
        "test", "wait", "exit", "exec", "trap", "eval",
        "command", "type", "hash", "bind", "let",
        "enable", "times", "shift", "set", "dirs",
    }
    _cmd_alt = "|".join(sorted(_shell_cmds, key=len,
                                reverse=True))

    def _shell_line(line):
        stripped = re.sub(
            r"^\s*(?:[-*•]\s*)?(?:\$\s*)?"
            r"(?:(?:command|cmd|terminal)\s*:\s*)?",
            "", line, flags=re.I)
        start = re.match(
            r"\s*(?:sudo\s+)?(" + _cmd_alt + r")\b",
            stripped)
        pipe_ctx = bool(re.search(
            r"(?:\b(?:" + _cmd_alt + r")\b"
            r"|\./[\w./-]+|[\w-]+\.sh\b)"
            r"[^|=\n]*\|\s*(?:sudo\s+)?(?:" + _cmd_alt
            + r")\b", line))
        redirect_ctx = False
        if start:
            rest = stripped[start.end():]
            m_red = re.search(
                r"(?:\s|^)(?:\d?>>?|&>>?|>&\d|\d>&\d|<<<?"
                r"|<(?![<=]))"
                r"\s*([^\s;|&]+)?", rest)
            if m_red:
                before = rest[:m_red.start()].strip()
                target = m_red.group(1) or ""
                op = m_red.group(0)
                if (before or "." in target or "/" in target
                        or ">>" in op or "<<" in op
                        or "&" in op
                        or start.group(1) in _shell_strong):
                    redirect_ctx = True
        # Shell chaining/background/substitution/variable
        # bhi galat bolta tha: python server.py & "and",
        # echo $(date) "dollars (date)", echo $HOME
        # "dollars HOME", mkdir build && cd build sirf
        # "and", kill %1 "modulo 1", ls *.txt mein star
        # gayab. Sirf command/script/assignment se shuru
        # hone wali line mein badlo; prose Ram && Shyam,
        # code if (a && b), paisa $10, variable $x hai
        # aur ganit 2 * 3 nahi phanste.
        script_start = bool(re.match(
            r"\s*(?:\./[\w./-]+|[\w-]+\.sh)\b", stripped))
        assign_start = bool(re.match(
            r"\s*[A-Za-z_]\w*=(?!=)", stripped))
        shell_start = bool(start) or script_start
        subst_ctx = bool(re.search(
            r"(?:\$\(\s*|`)(?:sudo\s+)?(?:(?:" + _cmd_alt
            + r")\b|\./[\w./-]+)", line)) and (
            shell_start or assign_start)
        var_ctx = (shell_start or assign_start) and bool(
            re.search(r"\$(?:\{[A-Za-z_]\w*\}"
                      r"|[A-Za-z_]\w*|[?#!@$*]|\d(?!\d))",
                      line))
        chain_ctx = shell_start and bool(re.search(
            r"(?:&&|\|\||;)\s*(?:sudo\s+)?(?:(?:"
            + _cmd_alt + r")\b|\./[\w./-]+)", line))
        bg_ctx = shell_start and bool(re.search(
            r"(?<![&>])&(?![&>])\s*(?:$|;?\s*(?:sudo\s+)?"
            r"(?:(?:" + _cmd_alt + r")\b|\./[\w./-]+))",
            line))
        glob_ctx = shell_start and bool(re.search(
            r"(?<=[\s/])\*(?=[.\s]|$)", line))
        job_ctx = bool(start) and start.group(1) in (
            "kill", "fg", "bg") and bool(
            re.search(r"%\d+\b", line))
        # Shell ke baaki roop bhi bigadte the: echo ~
        # mein ~ gayab, ls ~ankit/projects "bitwise not
        # ankit", ls ~/Documents/notes.txt "lagbhag slash
        # Documents" (path mein dot-file ho to home wala
        # niyam miss), mkdir src/{a,b} "src set a,b",
        # echo {1..5} vaise ka vaisa, [[ -f file.txt ]]
        # "list minus f", (cd build && make) bracket
        # samet, echo $((2 + 3)) "dollars bracket".
        # Sirf shell sandarbh mein badlo; prose ~5
        # lagbhag, set {a, b, c}, x = {1, 2, 3},
        # [[Note]], (hello world) aur quote ke andar
        # wala "~/x" / "{a,b}" (bash mein expand nahi
        # hota) nahi phanste.
        for_ctx = bool(re.match(
            r"\s*for\s+[A-Za-z_]\w*\s+in\s+", stripped))
        test_ctx = bool(re.match(
            r"\s*(?:(?:if|while|until)\s+)?\[\[?\s",
            stripped)) and bool(re.search(
            r"\]\]|\s\](?=\s|;|$)", stripped))
        subshell_ctx = bool(re.match(
            r"\s*\(\s*(?:sudo\s+)?(?:" + _cmd_alt
            + r")\b", stripped))
        arith_ctx = bool(
            re.search(r"\$\(\(|\$\[", line)) and (
            shell_start or assign_start or for_ctx
            or test_ctx) or bool(re.match(
            r"\s*(?:(?:if|while|for)\s+)?\(\(", stripped))
        home_ctx = (shell_start or assign_start
                    or test_ctx or subshell_ctx
                    or for_ctx) and bool(
            re.search(
                r"(?<![\w\"'\\])~(?:[A-Za-z_]\w*)?"
                r"(?=/|\s|$|;|&|\||\)|:)", line))
        brace_ctx = (shell_start or for_ctx
                     or subshell_ctx) and bool(re.search(
            r"\{[^{}\s]+(?:,[^{}\s]+|\.\.[^{}\s]+)\}",
            line))
        # Shell control structure bhi bigadte the:
        # greet() { echo hi; } sirf "greet echo hi",
        # case $x in 1) ...;; *) ... esac mein dollars,
        # ;; aur band bracket bachte the, select/until/
        # while-do-done mein $opt "dollars opt", local
        # name=$1 "1 dollars" bolta tha. Sirf pakke
        # shell roop pakdo: function header ke baad {,
        # case ... in, pattern) ... ;; jiska body
        # command ho, select ...; do, while/until ...;
        # do, if command ...; then, local/declare/
        # typeset/readonly ke baad assignment ya flag.
        # Prose "In case of rain", "Select the option",
        # "local name is Ankit", Python/C wale if/while
        # bracket roop nahi phanste.
        func_ctx = bool(re.match(
            r"\s*(?:function\s+[A-Za-z_]\w*"
            r"(?:\s*\(\s*\))?"
            r"|(?!if\b|while\b|for\b|switch\b|catch\b)"
            r"[A-Za-z_]\w*\s*\(\s*\))\s*\{", stripped))
        case_ctx = bool(re.match(
            r"\s*case\s+\S+\s+in\b", stripped))
        # Dhyaan: pehle wale niyam 1) / a) ko "1," / "a,"
        # aur *) ko ")" bana dete hain, isliye pattern
        # line ke ye bache hue roop bhi pakdo — shart
        # wahi hai, aakhir mein ;; aur body command ho.
        pattern_ctx = bool(re.match(
            r"\s*(?:[^\s;()]+\s*\)|[A-Za-z0-9_.*?/-]+,"
            r"|\)|\*)\s+(?:sudo\s+)?(?:(?:"
            + _cmd_alt + r")\b|break\b|continue\b"
            r"|return\b|exit\b|[A-Za-z_]\w*=)", stripped)
            ) and bool(re.search(r";;&?\s*$|;&\s*$",
                                 stripped))
        esac_ctx = bool(re.match(r"\s*esac\s*$", stripped))
        select_ctx = bool(re.match(
            r"\s*select\s+[A-Za-z_]\w*\s+in\s+.+;"
            r"\s*do\b", stripped))
        loop_ctx = bool(re.match(
            r"\s*(?:while|until)\s+.+;\s*do\b", stripped))
        if_shell_ctx = bool(re.match(
            r"\s*if\s+(?:!\s*)?(?:command\b|test\b"
            r"|\[\[?\s|(?:sudo\s+)?(?:" + _cmd_alt
            + r")\b)", stripped)) and bool(re.search(
            r";\s*then\b", stripped))
        decl_ctx = bool(re.match(
            r"\s*(?:local|declare|typeset|readonly)"
            r"(?:\s+-[A-Za-z]+)*\s+[A-Za-z_]\w*"
            r"(?:=|\s*$)", stripped))
        ctrl_ctx = (func_ctx or case_ctx or pattern_ctx
                    or esac_ctx or select_ctx or loop_ctx
                    or if_shell_ctx or decl_ctx)
        # Process substitution aur shell builtin bhi
        # bigadte the: diff <(ls dir1) "chhota hai (ls",
        # exec > log.txt redirect nahi pakda, trap
        # 'echo bye' EXIT / read -p 'Enter name: ' name /
        # set -euo pipefail / . ./env.sh vaise ke vaise
        # ya "minus p" bolte the. Sirf pakke roop:
        # <(command / >(command, exec ke baad command ya
        # redirect, trap ke baad signal naam, read ke
        # baad flag, set ke baad +/-flag, dot/source ke
        # baad path, shift/umask/ulimit ka poora roop.
        # Prose "The trap is set", "Read the option",
        # "Shift 2 baje hai", "a >(b) ganit" nahi phanste.
        procsub_ctx = shell_start and bool(re.search(
            r"[<>]\(\s*(?:sudo\s+)?(?:(?:"
            + _cmd_alt + r")\b|\./[\w./-]+)", line))
        exec_ctx = bool(re.match(
            r"\s*exec\s+(?:-[A-Za-z]+\s+)*"
            r"(?:(?:sudo\s+)?(?:(?:" + _cmd_alt
            + r")\b|\./[\w./-]+)|\d?>>?|&>>?)",
            stripped))
        trap_ctx = bool(re.match(
            r"\s*trap\s+(?:-[A-Za-z]+\s*$"
            r"|(?:'[^']*'|\"[^\"]*\"|\S+)\s+"
            r"(?:EXIT|ERR|DEBUG|RETURN|INT|TERM|HUP|QUIT"
            r"|KILL|USR1|USR2|PIPE|ALRM|CHLD|CONT|STOP"
            r"|TSTP|-|0)\b)", stripped))
        read_ctx = bool(re.search(
            r"(?:^|\bwhile\s+|\buntil\s+|;\s*do\s+"
            r"|\bdo\s+)read\s+-[A-Za-z]", stripped))
        dot_ctx = bool(re.match(
            r"\s*(?:\.\s+\S+|source\s+"
            r"(?:~|/|\.|[\w-]+\.sh\b))", stripped))
        set_ctx = bool(re.match(
            r"\s*set\s+(?:[+-][A-Za-z]+\b|--\s)",
            stripped))
        misc_ctx = bool(re.match(
            r"\s*(?:shift(?:\s+\d+)?\s*$"
            r"|umask\s+[0-7]{3,4}\s*$"
            r"|ulimit\s+-[A-Za-z]\b)", stripped))
        builtin_ctx = (exec_ctx or trap_ctx or read_ctx
                       or dot_ctx or set_ctx or misc_ctx)
        # Baaki builtin ke flag bhi "minus" bolte the:
        # mapfile -t, command -v, type -a, jobs -l,
        # hash -r, complete -F, printf '%05d' "percent
        # zero 5 d", pushd /tmp "by tmp", disown/wait
        # %1 "modulo 1", alias ll='ls -la' "dash l a",
        # getopts 'ab:' vaise ka vaisa, kill -9 "minus
        # 9", let 'x = 5' mein quote "feet" ban jata
        # tha, test -f "minus f". Sirf line-shuru pakke
        # roop (flag/argument ke saath); prose "The
        # command is ready", "Type the answer", "Help
        # me", "Wait for me", "Let x be 5" nahi phanste.
        builtin2_ctx = bool(re.match(
            r"\s*(?:(?:mapfile|readarray)\s+-"
            r"|command\s+(?:-[vVp]\b|(?:sudo\s+)?(?:"
            + _cmd_alt + r")\b)"
            r"|type\s+(?:-[atpPf]\b|[A-Za-z_][\w.-]*\s*$)"
            r"|jobs\s+-[lprsn]\b|hash\s+-[rlpdt]\b"
            r"|complete\s+-[FWAoprD]\b"
            r"|compgen\s+-[AWfdcvekugsba]\b"
            r"|printf\s+(?:-v\s+\S+\s+)?['\"]?%"
            r"|printf\s+-v\b"
            r"|printf\s+['\"][^'\"]*backslash\b"
            r"|pushd(?:\s+\S+)?\s*$|popd(?:\s+[+-]\d+)?\s*$"
            r"|dirs\s+-[vclp]\b"
            r"|disown(?:\s+(?:-a|-h|%\d+))?\s*$"
            r"|wait(?:\s+(?:-n|%\d+|\d+))?\s*$"
            r"|alias\s+[A-Za-z_]\w*="
            r"|unalias\s+(?:-a\b|[A-Za-z_]\w*\s*$)"
            r"|getopts\s+['\"]"
            r"|export\s+-[fpn]\b"
            r"|(?:readonly|declare|local|typeset)\s+-p\b"
            r"|history\s+-[cdarwns]\b|fc\s+-[lse]\b"
            r"|bind\s+-[xplqur]\b"
            r"|enable\s+(?:-n\s+\S+|-a\b|[A-Za-z_]\w*\s*$)"
            r"|help\s+-[msd]\b"
            r"|let\s+['\"]?[A-Za-z_]\w*\s*(?:=|\+\+|--)"
            r"|kill\s+-(?:\d+|SIG[A-Z]+|[A-Z]+|l|s\b)"
            r"|pkill\s+-[fux]\b"
            r"|shopt\s+-[suqp]\b"
            r"|builtin\s+(?:sudo\s+)?(?:" + _cmd_alt + r")\b"
            r"|test\s+(?:!\s*)?-[fdeznrwxsLh]\b"
            r"|test\s+\S+\s+-(?:eq|ne|gt|lt|ge|le)\b)",
            stripped.replace(" ", " ")))
        if builtin2_ctx and re.search(
                r"(?:\s|^)(?:\d?>>?|&>>?|>&\d|\d>&\d"
                r"|<<<?|<(?![<=]))\s*[^\s;|&]+", line):
            redirect_ctx = True
        if builtin2_ctx and re.search(
                r"\$(?:\{[A-Za-z_]\w*\}|[A-Za-z_]\w*"
                r"|[?#!@$*\-]|\d(?!\d))", line):
            var_ctx = True
        if (for_ctx or subshell_ctx) and re.search(
                r"(?<=[\s/])\*(?=[.\s]|$)", line):
            glob_ctx = True
        if (test_ctx or for_ctx or subshell_ctx
                or ctrl_ctx or arith_ctx) and \
                re.search(r"\$(?:\{[A-Za-z_]\w*\}"
                          r"|[A-Za-z_]\w*|[?#!@$*]"
                          r"|\d(?!\d))", line):
            var_ctx = True
        if (test_ctx or subshell_ctx or arith_ctx
                or ctrl_ctx) and \
                re.search(
                    r"(?:&&|\|\||;)\s*(?:sudo\s+)?"
                    r"(?:(?:" + _cmd_alt
                    + r")\b|\./[\w./-]+)", line):
            chain_ctx = True
        if (loop_ctx or if_shell_ctx) and re.search(
                r"(?:\s|^)(?:\d?>>?|&>>?|>&\d|\d>&\d"
                r"|<<<?|<(?![<=]))\s*[^\s;|&]+", line):
            redirect_ctx = True
        if (procsub_ctx or exec_ctx) and re.search(
                r"(?:\s|^)(?:\d?>>?|&>>?|>&\d|\d>&\d"
                r"|<<<?|<(?![<=]))\s*[^\s;|&]+", line):
            redirect_ctx = True
        if (procsub_ctx or builtin_ctx) and re.search(
                r"\$(?:\{[A-Za-z_]\w*\}"
                r"|[A-Za-z_]\w*|[?#!@$*\-]"
                r"|\d(?!\d))", line):
            var_ctx = True
        # Parameter expansion bhi bigadta tha:
        # ${arr[@]} "dollars arr index at", ${#str} mein
        # lambai gayab, ${str^^} "power power",
        # ${str//old/new} "floor division",
        # ${var:-default} "var:minus default" aur
        # ${var:=default} walrus ban jata tha. Sirf
        # shell sandarbh (command/assignment/for/test/
        # control se shuru line, ya akeli ${...} wali
        # example line) mein badlo; JS template
        # `Hello ${name}` aur prose wala ${name} nahi
        # phanste.
        param_ctx = (shell_start or assign_start
                     or for_ctx or test_ctx
                     or subshell_ctx or ctrl_ctx
                     or builtin_ctx or procsub_ctx
                     or bool(re.match(
                         r"\s*(?:[-*•]\s*)?\$\{",
                         line))
                     or bool(re.match(
                         r"\s*(?:example|command|cmd"
                         r"|terminal|shell|bash)\s*:",
                         line, flags=re.I))) and bool(
            re.search(r"\$\{[^{}]+\}", line))
        if param_ctx:
            var_ctx = True
        if not (pipe_ctx or redirect_ctx or subst_ctx
                or var_ctx or chain_ctx or bg_ctx
                or glob_ctx or job_ctx or home_ctx
                or brace_ctx or test_ctx or subshell_ctx
                or arith_ctx or ctrl_ctx or procsub_ctx
                or builtin_ctx or param_ctx
                or builtin2_ctx):
            return line
        line = re.sub(
            r"^(\s*)\$\s+(?=(?:sudo\s+)?(?:" + _cmd_alt
            + r")\b)", r"\1prompt ", line)

        def _quoted_before(s, pos):
            return (s[:pos].count('"') % 2 == 1
                    or s[:pos].count("'") % 2 == 1)

        if ctrl_ctx:
            _pre = r"^(\s*(?:[-*•]\s*)?(?:\$\s*)?)"
            line = re.sub(r'"(\$[A-Za-z_]\w*)"', r"\1",
                          line)
            if func_ctx:
                def _func_repl(m):
                    name = m.group(2) or m.group(3)
                    rest = m.group(4).strip()
                    head = (m.group(1) + name
                            + " naam ka function banao")
                    return head + (", " + rest if rest
                                   else "")
                line = re.sub(
                    _pre + r"(?:function\s+([A-Za-z_]\w*)"
                    r"(?:\s*\(\s*\))?"
                    r"|([A-Za-z_]\w*)\s*\(\s*\))"
                    r"\s*\{\s*(.*)$", _func_repl, line)
                line = re.sub(r"\s*;?\s*\}\s*$", "", line)
            if case_ctx or pattern_ctx or esac_ctx:
                line = re.sub(
                    _pre + r"case\s+\"?(\$?[\w{}]+)\"?"
                    r"\s+in\b\s*", r"\1case \2 par, ",
                    line)
                line = re.sub(r"\s*;;&?\s*", ", ", line)
                line = re.sub(r"\s*;&\s*", ", ", line)

                def _pattern_repl(m):
                    pat = m.group(2)
                    parts = []
                    for part in pat.split("|"):
                        if part == "*":
                            parts.append("koi bhi aur")
                        elif part.startswith("*."):
                            parts.append(
                                "koi bhi dot " + part[2:])
                        elif part.endswith(".*"):
                            parts.append(
                                part[:-2] + " dot koi bhi")
                        else:
                            parts.append(part.replace(
                                "*", "koi bhi"))
                    return (m.group(1) + "agar "
                            + " ya ".join(parts)
                            + " ho to ")
                line = re.sub(
                    r"(^|,\s*)([^\s,;()]+(?:\|[^\s,;()]+)*)"
                    r"\)\s+", _pattern_repl, line)
                # Pehle wale niyam se bache roop: "1, echo"
                # / "a, echo" / ") echo" (asal mein 1) /
                # a) / *) tha) — sirf case/pattern sandarbh
                # mein, body command ho tabhi.
                line = re.sub(
                    r"(^|par,\s*|,\s*)(\d+|[A-Za-z]),\s+"
                    r"(?=(?:sudo\s+)?(?:(?:" + _cmd_alt
                    + r")\b|break\b|continue\b|return\b"
                    r"|exit\b))",
                    r"\1agar \2 ho to ", line)
                line = re.sub(
                    _pre + r"\)\s+(?=(?:sudo\s+)?(?:(?:"
                    + _cmd_alt + r")\b|break\b"
                    r"|continue\b|return\b|exit\b))",
                    r"\1agar koi bhi aur ho to ", line)
                line = re.sub(r"\besac\b", "case khatam",
                              line)
                line = re.sub(r",\s*case khatam",
                              ", case khatam", line)
                line = re.sub(r",\s*$", "", line)
            if select_ctx:
                line = re.sub(
                    _pre + r"select\s+([A-Za-z_]\w*)\s+in"
                    r"\s+(.+?);\s*do\b",
                    r"\1select \2 in \3 mein se chuno, do",
                    line)
            if if_shell_ctx:
                line = re.sub(_pre + r"if\s+!\s+",
                              r"\1if not ", line)
            if decl_ctx:
                _flag_words = {
                    "i": "integer", "r": "readonly",
                    "a": "array",
                    "A": "associative array",
                    "x": "export", "n": "reference",
                }

                def _decl_repl(m):
                    flags = m.group(3) or ""
                    if "p" in flags:
                        return (m.group(1) + m.group(2)
                                + ", ghoshna dikhao ")
                    words = []
                    for ch in flags.replace("-", "") \
                            .replace(" ", ""):
                        if ch in _flag_words:
                            words.append(_flag_words[ch])
                    return (m.group(1) + m.group(2)
                            + (" " + " ".join(words)
                               if words else "") + " ")
                line = re.sub(
                    _pre + r"(local|declare|typeset"
                    r"|readonly)((?:\s+-[A-Za-z]+)*)\s+",
                    _decl_repl, line)
        if procsub_ctx:
            prev = None
            while prev != line:
                prev = line
                line = re.sub(
                    r"<\(\s*((?:sudo\s+)?(?:(?:"
                    + _cmd_alt
                    + r")\b|\./[\w./-]+)[^()]*?)\)",
                    r"process substitution, \1 ka output "
                    r"file ki tarah", line)
                line = re.sub(
                    r">\(\s*((?:sudo\s+)?(?:(?:"
                    + _cmd_alt
                    + r")\b|\./[\w./-]+)[^()]*?)\)",
                    r"process substitution, output \1 ko",
                    line)
        if builtin_ctx:
            _pre = r"^(\s*(?:[-*•]\s*)?(?:\$\s*)?)"
            if exec_ctx:
                line = re.sub(
                    _pre + r"exec\s+",
                    r"\1exec, current shell ki jagah ",
                    line)
            if dot_ctx:
                line = re.sub(
                    _pre + r"\.\s+(\S+)",
                    r"\1dot source, current shell mein "
                    r"\2 chalao", line)
                line = re.sub(
                    _pre + r"source\s+(\S+)",
                    r"\1source, current shell mein "
                    r"\2 chalao", line)
            if trap_ctx:
                def _trap_repl(m):
                    body = m.group(2).strip("'\"")
                    sigs = m.group(3).strip()
                    if body == "-":
                        return (m.group(1) + "trap, "
                                + sigs + " signal ka trap "
                                "hatao")
                    if body == "":
                        return (m.group(1) + "trap, "
                                + sigs + " signal ignore "
                                "karo")
                    return (m.group(1) + "trap, " + sigs
                            + " signal par " + body
                            + " chalao")
                line = re.sub(
                    _pre + r"trap\s+('[^']*'|\"[^\"]*\""
                    r"|\S+)\s+((?:EXIT|ERR|DEBUG|RETURN"
                    r"|INT|TERM|HUP|QUIT|KILL|USR1|USR2"
                    r"|PIPE|ALRM|CHLD|CONT|STOP|TSTP|-|0)"
                    r"(?:\s+(?:EXIT|ERR|DEBUG|RETURN|INT"
                    r"|TERM|HUP|QUIT|KILL|USR1|USR2|PIPE"
                    r"|ALRM|CHLD|CONT|STOP|TSTP|0))*)\s*$",
                    _trap_repl, line)
                line = re.sub(
                    _pre + r"trap\s+-([A-Za-z]+)\s*$",
                    r"\1trap, lage hue trap dikhao", line)
            if read_ctx:
                def _read_repl(m):
                    rest = m.group(2).strip()
                    toks = re.findall(
                        r"'[^']*'|\"[^\"]*\"|\S+", rest)
                    notes, variables = [], []
                    i = 0
                    while i < len(toks):
                        tok = toks[i]
                        if tok.startswith("-") \
                                and len(tok) > 1 \
                                and tok[1].isalpha() \
                                and not variables:
                            flags = tok[1:]
                            j = 0
                            while j < len(flags):
                                ch = flags[j]
                                arg = None
                                if ch in "pantNdui":
                                    if j + 1 < len(flags):
                                        arg = flags[j + 1:]
                                        j = len(flags)
                                    elif i + 1 < len(toks):
                                        i += 1
                                        arg = toks[i]
                                    j += 1
                                else:
                                    j += 1
                                arg = (arg or "").strip(
                                    "'\"")
                                if ch == "p":
                                    notes.append(
                                        "prompt " + arg
                                        + " dikhakar")
                                elif ch == "s":
                                    notes.append(
                                        "input chhupakar")
                                elif ch == "r":
                                    notes.append(
                                        "backslash jaisa hai "
                                        "waisa rakhkar")
                                elif ch == "a":
                                    variables.append(
                                        arg + " array")
                                elif ch in "nN":
                                    notes.append(
                                        arg + " akshar")
                                elif ch == "t":
                                    notes.append(
                                        arg + " second "
                                        "timeout ke saath")
                                elif ch == "d":
                                    notes.append(
                                        "delimiter "
                                        + (arg or "khaali")
                                        + " tak")
                                elif ch == "e":
                                    notes.append(
                                        "readline editing "
                                        "ke saath")
                            i += 1
                        else:
                            variables.append(
                                tok.strip("'\""))
                            i += 1
                    out = m.group(1) + "read"
                    if notes:
                        out += ", " + ", ".join(notes)
                    if variables:
                        out += (", " + " ".join(variables)
                                + " mein input lo")
                    else:
                        out += ", input lo"
                    return out
                line = re.sub(
                    r"((?:^|\bwhile\s+|\buntil\s+"
                    r"|;\s*do\s+|\bdo\s+))read\s+"
                    r"(-[A-Za-z][^;]*)", _read_repl, line)
            if set_ctx:
                _set_words = {
                    "e": "error par rukna",
                    "u": "undefined variable par error",
                    "x": "har command trace dikhana",
                    "v": "line jaisi hai waisi dikhana",
                    "f": "glob band",
                    "C": "file overwrite rokna",
                    "a": "variable apne aap export",
                    "b": "background job turant batana",
                    "h": "command yaad rakhna",
                    "m": "job control",
                    "n": "command sirf padhna, chalana nahi",
                }
                _opt_words = {
                    "pipefail": "pipe mein koi bhi fail "
                                "to poora fail",
                    "errexit": "error par rukna",
                    "nounset": "undefined variable par "
                               "error",
                    "xtrace": "har command trace dikhana",
                    "vi": "vi editing mode",
                    "emacs": "emacs editing mode",
                }

                def _set_repl(m):
                    sign, flags, opt = (m.group(2),
                                        m.group(3) or "",
                                        m.group(4))
                    words = []
                    for ch in flags:
                        if ch == "o":
                            if opt:
                                words.append(
                                    _opt_words.get(opt, opt))
                        elif ch in _set_words:
                            words.append(_set_words[ch])
                    tail = (" band karo" if sign == "+"
                            else " chalu karo")
                    return (m.group(1) + "set, "
                            + ", ".join(words) + tail)
                line = re.sub(
                    _pre + r"set\s+([+-])([A-Za-z]+)"
                    r"(?:\s+([A-Za-z]+))?\s*$",
                    _set_repl, line)
                line = re.sub(
                    _pre + r"set\s+--\s+",
                    r"\1set, iske baad wale argument ", line)
            if misc_ctx:
                line = re.sub(
                    _pre + r"shift\s+(\d+)\s*$",
                    r"\1shift, argument \2 jagah aage "
                    r"khiskao", line)
                line = re.sub(
                    _pre + r"shift\s*$",
                    r"\1shift, argument ek jagah aage "
                    r"khiskao", line)
                line = re.sub(
                    _pre + r"umask\s+([0-7]{3,4})\s*$",
                    r"\1umask \2, nayi file ki default "
                    r"permission mask", line)
                _ulimit_words = {
                    "n": "khuli file ki hadd",
                    "u": "process ki hadd",
                    "v": "virtual memory ki hadd",
                    "s": "stack size ki hadd",
                    "a": "saari hadd dikhao",
                    "c": "core file ki hadd",
                    "f": "file size ki hadd",
                }
                line = re.sub(
                    _pre + r"ulimit\s+-([A-Za-z])"
                    r"(?:\s+(\S+))?\s*$",
                    lambda m: (
                        m.group(1) + "ulimit, "
                        + _ulimit_words.get(
                            m.group(2), "hadd")
                        + (" " + m.group(3)
                           if m.group(3) else "")),
                    line)
        if builtin2_ctx:
            _pre = r"^(\s*(?:[-*•]\s*)?(?:\$\s*)?)"

            def _path_words(p):
                p = p.strip("'\"")
                if p.startswith("/"):
                    p = "slash " + p[1:]
                return p.replace("/", " slash ")

            def _flag_letters(v):
                return re.sub(
                    r"\s+-([A-Za-z]+)\b",
                    lambda m: ", " + " ".join(m.group(1))
                    + " flag ke saath", v)

            # mapfile/readarray: flag ka matlab bolo,
            # array naam aur redirect baad wale niyam
            # sambhalte hain.
            def _mapfile_repl(m):
                cmd, rest = m.group(2), m.group(3)
                toks = re.findall(r"'[^']*'|\"[^\"]*\"|\S+",
                                  rest)
                notes, tail, i = [], [], 0
                _mf = {"t": "har line ke aakhir ka "
                            "newline hataakar",
                       "d": "delimiter se todkar",
                       "n": "sirf gin-ti line",
                       "s": "shuru ki line chhodkar",
                       "O": "diye index se shuru karke",
                       "u": "diye file descriptor se",
                       "C": "har kuch line par callback "
                            "chalakar"}
                while i < len(toks):
                    tok = toks[i]
                    if tok.startswith("-") and len(tok) > 1 \
                            and tok[1].isalpha() and not tail:
                        for ch in tok[1:]:
                            if ch in _mf:
                                notes.append(_mf[ch])
                            if ch in "dnsOCuc" \
                                    and i + 1 < len(toks):
                                i += 1
                                _arg = toks[i].strip("'\"")
                                if _arg:
                                    notes[-1] += " " + _arg
                                elif ch == "d":
                                    notes[-1] = (
                                        "null delimiter se "
                                        "todkar")
                        i += 1
                    else:
                        tail = toks[i:]
                        break
                out = m.group(1) + cmd + ", " + (
                    ", ".join(notes) + " " if notes else "")
                if tail:
                    out += tail[0] + " array mein bharo"
                    if len(tail) > 1:
                        out += " " + " ".join(tail[1:])
                return out
            line = re.sub(
                _pre + r"(mapfile|readarray)\s+(.+)$",
                _mapfile_repl, line)
            # command/type: kya hai, kahan milega.
            line = re.sub(
                _pre + r"command\s+-v\s+(\S+)\s*$",
                r"\1command, \2 kahan milega batao", line)
            line = re.sub(
                _pre + r"command\s+-V\s+(\S+)\s*$",
                r"\1command, \2 ka poora varnan batao", line)
            line = re.sub(
                _pre + r"command\s+-p\s+",
                r"\1command, default PATH se ", line)
            line = re.sub(
                _pre + r"command\s+(?=(?:sudo\s+)?(?:"
                + _cmd_alt + r")\b)",
                r"\1command, function ya alias chhodkar "
                r"seedha ", line)
            line = re.sub(
                _pre + r"type\s+-a\s+(\S+)\s*$",
                r"\1type, \2 ke saare roop dikhao", line)
            line = re.sub(
                _pre + r"type\s+-t\s+(\S+)\s*$",
                r"\1type, \2 kis prakar ka hai batao", line)
            line = re.sub(
                _pre + r"type\s+-[pP]\s+(\S+)\s*$",
                r"\1type, \2 ka path batao", line)
            line = re.sub(
                _pre + r"type\s+-f\s+(\S+)\s*$",
                r"\1type, function chhodkar \2 batao", line)
            line = re.sub(
                _pre + r"type\s+([A-Za-z_][\w.-]*)\s*$",
                r"\1type, \2 kya hai batao", line)
            # jobs/hash/dirs/history/fc/enable/help ke
            # flag shabdon mein.
            _simple_flags = [
                (r"jobs\s+-l\b", "jobs, process ID samet"),
                (r"jobs\s+-p\b", "jobs, sirf process ID"),
                (r"jobs\s+-r\b", "jobs, chalte hue"),
                (r"jobs\s+-s\b", "jobs, ruke hue"),
                (r"jobs\s+-n\b", "jobs, jinki haalat badli"),
                (r"hash\s+-r\b",
                 "hash, yaad rakhe command path saaf karo"),
                (r"hash\s+-l\b",
                 "hash, yaad rakhe path dobara "
                 "chalane layak roop mein dikhao"),
                (r"hash\s+-p\s+(\S+)\s+(\S+)",
                 r"hash, \2 ka path \1 yaad rakho"),
                (r"hash\s+-d\s+(\S+)",
                 r"hash, \1 ka yaad rakha path hatao"),
                (r"hash\s+-t\s+(\S+)",
                 r"hash, \1 ka yaad rakha path batao"),
                (r"dirs\s+-v\b",
                 "dirs, directory stack number samet "
                 "dikhao"),
                (r"dirs\s+-c\b",
                 "dirs, directory stack saaf karo"),
                (r"dirs\s+-l\b",
                 "dirs, poora path dikhao"),
                (r"dirs\s+-p\b",
                 "dirs, har directory alag line mein "
                 "dikhao"),
                (r"history\s+-c\b", "history saaf karo"),
                (r"history\s+-d\s+(\S+)",
                 r"history, \1 number wali entry hatao"),
                (r"history\s+-a\b",
                 "history, nayi entry file mein jodo"),
                (r"history\s+-r\b",
                 "history, file se padho"),
                (r"history\s+-w\b",
                 "history, file mein likho"),
                (r"history\s+-n\b",
                 "history, file ki nayi entry padho"),
                (r"history\s+-s\s+",
                 "history mein jodo "),
                (r"fc\s+-l\b",
                 "fc, pichli command list dikhao"),
                (r"fc\s+-s\b",
                 "fc, pichli command dobara chalao"),
                (r"fc\s+-e\s+(\S+)",
                 r"fc, pichli command \1 editor mein "
                 r"kholkar chalao"),
                (r"enable\s+-a\b",
                 "enable, saare builtin ki haalat dikhao"),
                (r"enable\s+-n\s+(\S+)",
                 r"enable, \1 builtin band karo"),
                (r"help\s+-m\s+(\S+)",
                 r"help, \1 ka man-page jaisa varnan"),
                (r"help\s+-s\s+(\S+)",
                 r"help, \1 ka chhota varnan"),
                (r"help\s+-d\s+(\S+)",
                 r"help, \1 ka varnan"),
                (r"export\s+-p\b",
                 "export, export hue variable dikhao"),
                (r"export\s+-f\s+(\S+)",
                 r"export, \1 function bachcho process "
                 r"ko do"),
                (r"export\s+-n\s+(\S+)",
                 r"export, \1 ka export hatao"),
                (r"readonly\s+-p\b",
                 "readonly, readonly variable dikhao"),
                (r"declare\s+-p\s+(\S+)",
                 r"declare, \1 ki ghoshna dikhao"),
                (r"declare\s+-p\b",
                 "declare, ghoshit variable dikhao"),
                (r"local\s+-p\b",
                 "local, local variable dikhao"),
                (r"typeset\s+-p\b",
                 "typeset, ghoshit variable dikhao"),
                (r"unalias\s+-a\b",
                 "unalias, saare alias hatao"),
                (r"unalias\s+([A-Za-z_]\w*)\s*$",
                 r"unalias, \1 alias hatao"),
                (r"disown\s+-a\b",
                 "disown, saare job shell se alag karo"),
                (r"disown\s+-h\s+%(\d+)",
                 r"disown, job \1 ko HUP signal se "
                 r"bachao"),
                (r"disown\s+%(\d+)",
                 r"disown, job \1 shell se alag karo"),
                (r"disown\s*$",
                 "disown, current job shell se alag karo"),
                (r"wait\s+-n\b",
                 "wait, agle khatam hone wale job ka "
                 "intezaar karo"),
                (r"wait\s+%(\d+)",
                 r"wait, job \1 ke khatam hone ka "
                 r"intezaar karo"),
                (r"wait\s+(\d+)\s*$",
                 r"wait, process \1 ke khatam hone ka "
                 r"intezaar karo"),
                (r"wait\s*$",
                 "wait, saare background job ke khatam "
                 "hone ka intezaar karo"),
                (r"shopt\s+-s\s+(\S+)",
                 r"shopt, \1 option chalu karo"),
                (r"shopt\s+-u\s+(\S+)",
                 r"shopt, \1 option band karo"),
                (r"shopt\s+-q\s+(\S+)",
                 r"shopt, \1 option chalu hai ya nahi "
                 r"jaancho"),
                (r"shopt\s+-p\b",
                 "shopt, option dobara chalane layak "
                 "roop mein dikhao"),
                (r"pkill\s+-f\s+(\S+)",
                 r"pkill, poori command line mein \1 "
                 r"mile to band karo"),
                (r"pkill\s+-x\s+(\S+)",
                 r"pkill, naam bilkul \1 ho to band karo"),
                (r"pkill\s+-u\s+(\S+)",
                 r"pkill, \1 user ke process band karo"),
            ]
            for _pat, _rep in _simple_flags:
                line = re.sub(
                    _pre + _pat,
                    lambda m, r=_rep: m.group(1) + re.sub(
                        r"\\(\d)",
                        lambda g: m.group(
                            int(g.group(1)) + 1), r),
                    line)
            line = re.sub(
                _pre + r"enable\s+([A-Za-z_]\w*)\s*$",
                r"\1enable, \2 builtin chalu karo", line)
            # complete/compgen: tab completion.
            line = re.sub(
                _pre + r"complete\s+-F\s+(\S+)\s+(\S+)\s*$",
                r"\1complete, \3 ke liye \2 function se "
                r"tab completion", line)
            line = re.sub(
                _pre + r"complete\s+-W\s+('[^']*'|\"[^\"]*\")"
                r"\s+(\S+)\s*$",
                lambda m: m.group(1) + "complete, "
                + m.group(3) + " ke liye in shabdon se "
                "tab completion: "
                + m.group(2).strip("'\""), line)
            line = re.sub(
                _pre + r"complete\s+-A\s+(\S+)\s+(\S+)\s*$",
                r"\1complete, \3 ke liye \2 wali tab "
                r"completion", line)
            line = re.sub(
                _pre + r"complete\s+-o\s+(\S+)\s+(\S+)\s*$",
                r"\1complete, \3 ke liye \2 option ke "
                r"saath tab completion", line)
            line = re.sub(
                _pre + r"complete\s+-p\s+(\S+)\s*$",
                r"\1complete, \2 ki completion setting "
                r"dikhao", line)
            line = re.sub(
                _pre + r"complete\s+-r\s+(\S+)\s*$",
                r"\1complete, \2 ki completion setting "
                r"hatao", line)
            _compgen_words = {
                "f": "file naam", "d": "directory naam",
                "c": "command naam", "v": "variable naam",
                "e": "export hue variable naam",
                "k": "keyword", "u": "user naam",
                "g": "group naam", "s": "service naam",
                "b": "builtin naam", "a": "alias naam",
            }
            line = re.sub(
                _pre + r"compgen\s+-A\s+(\S+)(?:\s+(\S+))?"
                r"\s*$",
                lambda m: m.group(1) + "compgen, " + m.group(2)
                + " wale completion naam banao"
                + (" jo " + m.group(3) + " se shuru hon"
                   if m.group(3) else ""), line)
            line = re.sub(
                _pre + r"compgen\s+-([fdcvekugsba])"
                r"(?:\s+(\S+))?\s*$",
                lambda m: m.group(1) + "compgen, "
                + _compgen_words.get(m.group(2), "naam")
                + " banao"
                + (" jo " + m.group(3) + " se shuru hon"
                   if m.group(3) else ""), line)
            line = re.sub(
                _pre + r"compgen\s+-W\s+('[^']*'|\"[^\"]*\")"
                r"(?:\s+(\S+))?\s*$",
                lambda m: m.group(1) + "compgen, in shabdon "
                "se completion naam banao: "
                + m.group(2).strip("'\""), line)
            # printf format: %05d "percent zero 5 d"
            # nahi, asal matlab bolo.
            def _printf_fmt(fmt):
                fmt = fmt.strip().strip("'\"")
                fmt = fmt.replace("backslash n", ", newline,")
                fmt = fmt.replace("backslash t", ", tab,")
                fmt = fmt.replace("backslash r",
                                  ", carriage return,")
                fmt = fmt.replace("\\n", ", newline,")
                fmt = fmt.replace("\\t", ", tab,")
                _conv = {
                    "s": "string", "d": "number",
                    "i": "number", "f": "decimal number",
                    "F": "decimal number",
                    "x": "hex number", "X": "bada hex number",
                    "e": "scientific number",
                    "E": "scientific number",
                    "g": "general number",
                    "G": "general number",
                    "o": "octal number", "c": "akshar",
                    "b": "escape wala string",
                    "q": "quote wala roop",
                }

                def _spec(m):
                    flags, width, prec, conv = m.groups()
                    if conv == "%":
                        return " percent nishan "
                    words = []
                    if "-" in flags:
                        words.append("baayein taraf")
                    if width and "0" in flags and "-" not in flags:
                        words.append(width + " ank tak aage "
                                     "zero wala")
                    elif width:
                        words.append(width + " chaudi jagah "
                                     "wala")
                    if prec:
                        words.append(prec + " decimal tak")
                    words.append(_conv.get(conv, conv))
                    return " " + " ".join(words) + " "
                fmt = re.sub(
                    r"%([-+ #0]*)(\d*)(?:\.(\d+))?"
                    r"([sdfiFxXeEgGocbq%])", _spec, fmt)
                fmt = fmt.replace("|", ", khadi rekha,")
                return " ".join(fmt.split()).strip(" ,")

            def _printf_repl(m):
                var, fmt, args = (m.group(2), m.group(3),
                                  (m.group(4) or "").strip())
                out = m.group(1) + "printf"
                if var:
                    out += ", result " + var + " variable " \
                           "mein rakho"
                out += ", format " + _printf_fmt(fmt)
                if args:
                    out += ", " + args
                return out
            line = re.sub(
                _pre + r"printf\s+(?:-v\s+(\S+)\s+)?"
                r"('[^']*'|\"[^\"]*\"|%\S+)\s*(.*)$",
                _printf_repl, line)
            # pushd/popd/builtin: path "by tmp" na bane.
            line = re.sub(
                _pre + r"pushd\s+([+-]\d+)\s*$",
                r"\1pushd, stack mein \2 number wali "
                r"directory upar lao", line)
            line = re.sub(
                _pre + r"pushd\s+(\S+)\s*$",
                lambda m: m.group(1) + "pushd, "
                + _path_words(m.group(2))
                + " par jao aur purani directory stack "
                  "mein rakho", line)
            line = re.sub(
                _pre + r"pushd\s*$",
                r"\1pushd, stack ki upar wali do directory "
                r"badlo", line)
            line = re.sub(
                _pre + r"popd\s+([+-]\d+)\s*$",
                r"\1popd, stack mein \2 number wali "
                r"directory hatao", line)
            line = re.sub(
                _pre + r"popd\s*$",
                r"\1popd, stack se pichli directory par "
                r"wapas jao", line)
            line = re.sub(
                _pre + r"builtin\s+",
                r"\1builtin, builtin hi chalao, ", line)
            line = re.sub(r"\s(/[\w./-]+)",
                          lambda m: " " + _path_words(
                              m.group(1)), line) \
                if "builtin, builtin" in line else line
            # alias/getopts/let/bind.
            line = re.sub(
                _pre + r"alias\s+([A-Za-z_]\w*)=('[^']*'"
                r"|\"[^\"]*\"|\S+)\s*$",
                lambda m: m.group(1) + "alias, " + m.group(2)
                + " naam se " + _flag_letters(
                    m.group(3).strip("'\"")) + " chalega",
                line)
            def _getopts_repl(m):
                spec, var = m.group(2), m.group(3)
                silent = spec.startswith(":")
                if silent:
                    spec = spec[1:]
                parts, i = [], 0
                while i < len(spec):
                    ch = spec[i]
                    if i + 1 < len(spec) \
                            and spec[i + 1] == ":":
                        parts.append(ch + " flag jiske "
                                     "saath value aati hai")
                        i += 2
                    else:
                        parts.append(ch + " flag")
                        i += 1
                return (m.group(1) + "getopts, "
                        + ", ".join(parts) + ", " + var
                        + " variable mein"
                        + (", galti ka sandesh chup rakho"
                           if silent else ""))
            line = re.sub(
                _pre + r"getopts\s+['\"]([^'\"]+)['\"]"
                r"\s+([A-Za-z_]\w*)", _getopts_repl, line)
            line = re.sub(
                _pre + r"let\s+('[^']*'|\"[^\"]*\"|\S+)\s*$",
                lambda m: m.group(1) + "let, arithmetic "
                + m.group(2).strip("'\""), line)
            def _bind_key(k):
                k = k.replace("\\C-", "Ctrl ").replace(
                    "\\M-", "Alt ").replace("\\e", "Escape")
                return k.strip("'\"")
            line = re.sub(
                _pre + r"bind\s+-x\s+['\"]\"?([^'\"]+?)\"?"
                r"\s*:\s*([^'\"]+)['\"]\s*$",
                lambda m: m.group(1) + "bind, "
                + _bind_key(m.group(2))
                + " dabane par " + m.group(3).strip()
                + " command chalao", line)
            _bind_flags = [
                (r"bind\s+-p\b",
                 "bind, key binding dobara chalane layak "
                 "roop mein dikhao"),
                (r"bind\s+-l\b",
                 "bind, readline function ke naam dikhao"),
                (r"bind\s+-q\s+(\S+)",
                 r"bind, \1 kis key se bandha hai batao"),
                (r"bind\s+-u\s+(\S+)",
                 r"bind, \1 ki key binding hatao"),
                (r"bind\s+-r\s+(\S+)",
                 r"bind, \1 key ki binding hatao"),
            ]
            for _pat, _rep in _bind_flags:
                line = re.sub(
                    _pre + _pat,
                    lambda m, r=_rep: m.group(1) + re.sub(
                        r"\\(\d)",
                        lambda g: m.group(
                            int(g.group(1)) + 1), r), line)
            # kill signal: number/naam ka matlab bolo.
            _signals = {
                "1": "HUP, terminal band", "2": "INT, "
                "Ctrl C jaisa roko", "3": "QUIT",
                "6": "ABRT", "9": "KILL, turant band, "
                "mana nahi kar sakta", "15": "TERM, "
                "band hone ko kaho", "18": "CONT, "
                "aage badho", "19": "STOP, roko",
                "20": "TSTP, Ctrl Z jaisa roko",
            }
            _sig_names = {
                "HUP": "1", "INT": "2", "QUIT": "3",
                "ABRT": "6", "KILL": "9", "TERM": "15",
                "CONT": "18", "STOP": "19", "TSTP": "20",
                "USR1": "10", "USR2": "12", "PIPE": "13",
                "ALRM": "14", "CHLD": "17",
            }

            def _kill_repl(m):
                sig, rest = m.group(2), (m.group(3) or "")
                rest = rest.strip()
                if sig == "l":
                    return (m.group(1) + "kill, signal ke "
                            "naam dikhao")
                name = sig[3:] if sig.startswith("SIG") \
                    else sig
                if name.isdigit():
                    desc = _signals.get(name, name
                                        + " number")
                    head = ("kill, " + name + " number "
                            "signal (" + desc + ")")
                elif name in _sig_names:
                    head = ("kill, " + name + " signal ("
                            + _signals.get(
                                _sig_names[name], name)
                            + ")")
                else:
                    head = "kill, " + name + " signal"
                if rest.startswith("%"):
                    return (m.group(1) + head + " job "
                            + rest[1:] + " ko bhejo")
                return (m.group(1) + head
                        + (" process " + rest + " ko bhejo"
                           if rest else " bhejo"))
            line = re.sub(
                _pre + r"kill\s+-(\d+|SIG[A-Z]+|[A-Z]+|l)"
                r"(?:\s+(%\d+|\d+))?\s*$", _kill_repl, line)
            line = re.sub(
                _pre + r"kill\s+-s\s+(\S+)\s+(%\d+|\d+)\s*$",
                lambda m: _kill_repl(type("M", (), {
                    "group": lambda self, n: (
                        m.group(1) if n == 1 else
                        m.group(2) if n == 2 else
                        m.group(3))})()), line)
            # test command: [ ] jaisa hi matlab.
            _test_unary = {
                "f": "file hai ya nahi",
                "d": "directory hai ya nahi",
                "e": "maujood hai ya nahi",
                "z": "empty string hai ya nahi",
                "n": "non-empty hai ya nahi",
                "r": "padh sakte hain ya nahi",
                "w": "likh sakte hain ya nahi",
                "x": "execute kar sakte hain ya nahi",
                "s": "khaali nahi hai ya nahi",
                "L": "symlink hai ya nahi",
                "h": "symlink hai ya nahi",
            }
            line = re.sub(
                _pre + r"test\s+(!\s*)?-([fdeznrwxsLh])"
                r"\s+(\S+)",
                lambda m: m.group(1) + "test, "
                + _path_words(m.group(4)) + " "
                + ("not " if m.group(2) else "")
                + _test_unary[m.group(3)], line)
            _test_binary = {
                "eq": "barabar hai", "ne": "barabar nahi hai",
                "gt": "se bada hai", "lt": "se chhota hai",
                "ge": "bada ya barabar hai",
                "le": "chhota ya barabar hai",
            }
            line = re.sub(
                r"\s-(eq|ne|gt|lt|ge|le)\s+",
                lambda m: " " + _test_binary[m.group(1)]
                + " ", line) \
                if re.match(r"\s*test\s", stripped) else line
            line = re.sub(
                _pre + r"test\s+(?=\S+\s+(?:barabar|se ))",
                r"\1test, ", line)
        if arith_ctx:
            def _arith_words(inner):
                inner = inner.strip()
                inner = re.sub(
                    r"\b(\d+)#([0-9A-Za-z@_]+)",
                    r"\2, base \1 mein", inner)
                inner = re.sub(r"([A-Za-z_]\w*)\+\+",
                               r"\1 increment", inner)
                inner = re.sub(r"\+\+([A-Za-z_]\w*)",
                               r"increment \1", inner)
                inner = re.sub(r"([A-Za-z_]\w*)--",
                               r"\1 decrement", inner)
                inner = re.sub(r"--([A-Za-z_]\w*)",
                               r"decrement \1", inner)
                for _op, _word in (
                        ("**", " power "), ("<=", " chhota "
                         "ya barabar "), (">=", " bada ya "
                         "barabar "), ("==", " barabar "),
                        ("!=", " barabar nahi "),
                        ("+=", " mein jodkar barabar "),
                        ("-=", " mein se ghataakar barabar "),
                        ("*=", " se guna karke barabar "),
                        ("/=", " se bhaag karke barabar "),
                        ("*", " guna "), ("/", " bhaag "),
                        ("%", " modulo "),
                        ("<", " chhota hai "),
                        (">", " bada hai "),
                        ("=", " barabar ")):
                    inner = inner.replace(_op, _word)
                inner = inner.replace("(", "bracket ")
                inner = inner.replace(")", "")
                return "arithmetic " + inner.strip()
            line = re.sub(
                r"\$\[([^\]]+)\]",
                lambda m: _arith_words(m.group(1)), line)
            line = re.sub(
                r"\$\(\((.+?)\)\)",
                lambda m: _arith_words(m.group(1)), line)
            line = re.sub(
                r"\(\((.+?)\)\)",
                lambda m: _arith_words(m.group(1)), line)
        if test_ctx:
            _unary = {
                "f": "file hai ya nahi",
                "d": "directory hai ya nahi",
                "e": "maujood hai ya nahi",
                "z": "empty string hai ya nahi",
                "n": "non-empty hai ya nahi",
                "r": "padh sakte hain ya nahi",
                "w": "likh sakte hain ya nahi",
                "x": "execute kar sakte hain ya nahi",
                "s": "khaali nahi hai ya nahi",
                "L": "symlink hai ya nahi",
                "h": "symlink hai ya nahi",
            }
            _binary = {
                "-eq": "barabar hai",
                "-ne": "barabar nahi hai",
                "-gt": "se bada hai",
                "-lt": "se chhota hai",
                "-ge": "bada ya barabar hai",
                "-le": "chhota ya barabar hai",
            }

            def _test_words(inner):
                inner = inner.replace("&&", " aur ")
                inner = inner.replace("||", " ya ")
                inner = re.sub(
                    r"(?<![\w-])-([fdez nrwxsLh])\s+"
                    .replace(" ", ""),
                    lambda m: _unary[m.group(1)] + " ",
                    inner)
                for _op, _word in _binary.items():
                    inner = re.sub(
                        r"\s" + _op + r"\s",
                        " " + _word + " ", inner)
                inner = inner.replace("=~",
                                      " regex se match ")
                inner = inner.replace("==", " barabar ")
                inner = inner.replace("!=",
                                      " barabar nahi ")
                inner = re.sub(r"(?<![<>=!])=(?![=~])",
                               " barabar ", inner)
                inner = inner.replace("<", " se chhota hai ")
                inner = inner.replace(">", " se bada hai ")
                inner = re.sub(r"(?<![\w!])!\s+", "not ",
                               inner)
                return "test condition " + inner.strip()
            line = re.sub(
                r"\[\[\s+(.+?)\s+\]\]",
                lambda m: _test_words(m.group(1)), line)
            line = re.sub(
                r"(?<![\w\[])\[\s+(.+?)\s+\](?!\])",
                lambda m: _test_words(m.group(1)), line)
        if subshell_ctx:
            line = re.sub(
                r"^(\s*)\(\s*(.*)\)"
                r"(\s*(?:&&|\|\||;).*)?$",
                r"\1subshell mein \2\3", line)
        if param_ctx:
            def _param_word(word, pattern=False):
                word = word.strip().strip("'\"").strip()
                if pattern:
                    word = word.replace("*", " koi bhi ")
                    word = word.replace(".", " dot ")
                word = word.replace("/", " slash ")
                return " ".join(word.split())

            def _param_repl(match):
                inner = match.group(1).strip()
                special = {
                    "@": "saare argument",
                    "*": "saare argument",
                    "#": "argument ki ginti",
                    "?": "pichli command ka status",
                    "$": "current process ID",
                    "!": "background process ID",
                    "-": "current shell ke flags",
                }
                if inner in special:
                    return special[inner]
                if re.fullmatch(r"\d+", inner):
                    if inner == "0":
                        return "script ka naam"
                    return "argument " + inner
                # ${var:=default} upar walrus niyam se
                # "var walrus assignment default" ban
                # chuka hota hai; wahi roop pakdo.
                walrus = re.fullmatch(
                    r"([A-Za-z_]\w*)\s+walrus assignment"
                    r"\s+(.+)", inner)
                if walrus:
                    return (walrus.group(1)
                            + " variable, na ho ya khaali "
                            "ho to "
                            + _param_word(walrus.group(2))
                            + " set karke wahi")
                length = re.fullmatch(
                    r"#([A-Za-z_]\w*)"
                    r"(\[@\]|\[\*\])?", inner)
                if length:
                    if length.group(2):
                        return (length.group(1)
                                + " array mein kul element "
                                "ki ginti")
                    return (length.group(1)
                            + " variable ki lambai")
                if re.fullmatch(r"#[@*]", inner):
                    return "argument ki ginti"
                keys = re.fullmatch(
                    r"!([A-Za-z_]\w*)(\[@\]|\[\*\])",
                    inner)
                if keys:
                    return (keys.group(1)
                            + " array ki saari key")
                prefix = re.fullmatch(
                    r"!([A-Za-z_]\w*)[@*]", inner)
                if prefix:
                    return (prefix.group(1)
                            + " se shuru hone wale "
                            "variable ke naam")
                indirect = re.fullmatch(
                    r"!([A-Za-z_]\w*)", inner)
                if indirect:
                    return (indirect.group(1)
                            + " variable mein rakhe naam "
                            "wale variable ki value")
                parsed = re.fullmatch(
                    r"([A-Za-z_]\w*)"
                    r"(?:\[([^\]]*)\])?(.*)", inner,
                    flags=re.S)
                if not parsed:
                    return match.group(0)
                name, index, rest = parsed.groups()
                rest = rest or ""
                is_all = index in ("@", "*")
                if not rest:
                    if is_all:
                        return (name + " array ke saare "
                                "element")
                    if index is not None:
                        if index == "-1":
                            return (name + " array ka "
                                    "aakhri element")
                        return (name + " array ka index "
                                + index.strip()
                                + " wala element")
                    return name + " variable"
                base = name + (" array" if index
                               is not None
                               else " variable")
                default_ops = (
                    (":-", "na ho ya khaali ho to "),
                    ("-", "na ho to "),
                    (":=", "na ho ya khaali ho to "),
                    ("=", "na ho to "),
                    (":?", "na ho ya khaali ho to "
                           "galti batao"),
                    ("?", "na ho to galti batao"),
                    (":+", "ho to "),
                    ("+", "set ho to "),
                )
                for op, phrase in default_ops:
                    if rest.startswith(op):
                        word = _param_word(
                            rest[len(op):])
                        if op in (":?", "?"):
                            return (base + ", " + phrase
                                    + (", " + word
                                       if word else ""))
                        if op in (":+", "+"):
                            return (base + ", " + phrase
                                    + word
                                    + ", warna khaali")
                        tail = (" set karke wahi"
                                if op in (":=", "=")
                                else "")
                        return (base + ", " + phrase
                                + word + tail)
                slice_m = re.fullmatch(
                    r":\s*(-?\d+|[A-Za-z_]\w*"
                    r"|\$[A-Za-z_]\w*)"
                    r"(?::\s*(-?\d+|[A-Za-z_]\w*))?",
                    rest)
                if slice_m:
                    offset, count = slice_m.groups()
                    neg = offset.startswith("-") \
                        and offset[1:].isdigit()
                    if is_all:
                        if neg and not count:
                            return (name + " array ke "
                                    "aakhri "
                                    + offset[1:]
                                    + " element")
                        if count:
                            return (name + " array ke "
                                    "index " + offset
                                    + " se " + count
                                    + " element")
                        return (name + " array ke index "
                                + offset + " se aage ke "
                                "saare element")
                    if neg and not count:
                        return (base + " ke aakhri "
                                + offset[1:] + " akshar")
                    if neg:
                        return (base + " ke aakhir se "
                                + offset[1:]
                                + " pehle se " + count
                                + " akshar")
                    if count:
                        return (base + " ke offset "
                                + offset + " se "
                                + count + " akshar")
                    return (base + " ke offset "
                            + offset + " se aakhir tak")
                if rest.startswith("^^") \
                        or rest.startswith(",,"):
                    pat = _param_word(rest[2:],
                                      pattern=True)
                    word = ("bade aksharon mein"
                            if rest[0] == "^"
                            else "chhote aksharon mein")
                    return (base + " " + word
                            + (", pattern " + pat
                               if pat else ""))
                if rest.startswith("^") \
                        or rest.startswith(","):
                    pat = _param_word(rest[1:],
                                      pattern=True)
                    word = ("pehla akshar bada"
                            if rest[0] == "^"
                            else "pehla akshar chhota")
                    return (base + " ka " + word
                            + (", pattern " + pat
                               if pat else ""))
                if rest.startswith("/"):
                    if rest.startswith("//"):
                        scope, body = "saare ", rest[2:]
                    elif rest.startswith("/#"):
                        scope, body = "shuru ke ", rest[2:]
                    elif rest.startswith("/%"):
                        scope, body = "aakhir ke ", rest[2:]
                    else:
                        scope, body = "pehle ", rest[1:]
                    if "/" in body:
                        pat, repl = body.split("/", 1)
                    else:
                        pat, repl = body, ""
                    pat = _param_word(pat, pattern=True)
                    repl = _param_word(repl)
                    if not repl:
                        return (base + " mein se "
                                + scope + pat + " hatao")
                    return (base + " mein " + scope
                            + pat + " ko " + repl
                            + " se badlo")
                for op, phrase in (
                        ("##", "ke shuru se sabse lamba "
                               "milta hissa hatao, "
                               "pattern "),
                        ("#", "ke shuru se chhota milta "
                              "hissa hatao, pattern "),
                        ("%%", "ke aakhir se sabse lamba "
                               "milta hissa hatao, "
                               "pattern "),
                        ("%", "ke aakhir se chhota milta "
                              "hissa hatao, pattern ")):
                    if rest.startswith(op):
                        return (base + " " + phrase
                                + _param_word(
                                    rest[len(op):],
                                    pattern=True))
                transform = re.fullmatch(
                    r"@([QEPAKakULu])", rest)
                if transform:
                    words = {
                        "Q": "quote karke",
                        "E": "escape samajhkar",
                        "P": "prompt ki tarah",
                        "A": "assignment ke roop mein",
                        "K": "key value jodon mein",
                        "a": "ke flags",
                        "k": "key value alag alag",
                        "U": "bade aksharon mein",
                        "L": "chhote aksharon mein",
                        "u": "ka pehla akshar bada "
                             "karke",
                    }
                    return (base + " "
                            + words[transform.group(1)])
                return match.group(0)

            # Nested ${a:-${b}} mein pehle andar wala
            # badlega, phir bahar wala; isliye dohrao.
            for _ in range(4):
                new_line = re.sub(
                    r"\$\{([^{}]+)\}", _param_repl, line)
                if new_line == line:
                    break
                line = new_line
        if brace_ctx:
            def _brace_repl(m):
                if _quoted_before(m.string, m.start()):
                    return m.group(0)
                pre, body, suf = (m.group(1), m.group(2),
                                  m.group(3))
                rng = re.match(
                    r"(-?[\w$]+)\.\.(-?[\w$]+)"
                    r"(?:\.\.(-?\d+))?$", body)
                if rng:
                    core = ("brace expansion "
                            + rng.group(1) + " se "
                            + rng.group(2) + " tak")
                    if rng.group(3):
                        core += (" har " + rng.group(3)
                                 + " par")
                elif "," in body and all(
                        body.split(",")):
                    parts = [
                        p.replace("/", " slash ")
                         .replace(".", " dot ")
                        for p in body.split(",")]
                    core = ("brace expansion "
                            + ", ".join(parts))
                else:
                    return m.group(0)
                if pre.endswith("/"):
                    out = (pre[:-1].replace("/", " slash ")
                           + " slash " + core)
                elif pre.endswith("."):
                    out = pre[:-1] + " dot " + core
                elif pre:
                    out = (pre.replace("/", " slash ")
                           + " " + core)
                else:
                    out = core
                if suf.startswith("."):
                    out += " dot " + suf[1:]
                elif suf.startswith(("&", "|")):
                    out += " " + suf
                elif suf.startswith("/"):
                    out += " slash" + (
                        " " + suf[1:] if suf[1:] else "")
                elif suf and (suf[0].isalnum()
                              or suf[0] == "_"):
                    out += " " + suf
                elif suf:
                    out += suf
                if m.string[m.end():].startswith("{"):
                    out += " "
                return out
            line = re.sub(
                r"([^\s\"'{}]*)\{([^{}\s]+)\}"
                r"([^\s\"'{}]*)", _brace_repl, line)
        if home_ctx:
            def _home_repl(m):
                if _quoted_before(m.string, m.start()):
                    return m.group(0)
                user, path = m.group(1), m.group(2)
                base = (user + " ke home" if user
                        else "home")
                if not path:
                    return base
                if path == "/":
                    return base + " slash"
                words = (path[1:].replace("/", " slash ")
                         .replace(".", " dot "))
                return base + " slash " + words.strip()
            line = re.sub(
                r"(?<![\w\"'\\])~([A-Za-z_]\w*)?"
                r"(/[^\s;|&):,\"']*)?", _home_repl, line)
        if assign_start or (start and start.group(1)
                            == "export"):
            line = re.sub(r":(?!\//)(?=\$|/|home\b)",
                          " colon ", line)
        if test_ctx or arith_ctx or for_ctx or ctrl_ctx:
            line = re.sub(r";\s*(then|do|else|elif)\b",
                          r", \1", line)
            line = re.sub(r";\s*(fi|done)\b", r", \1",
                          line)
        if subst_ctx:
            prev = None
            while prev != line:
                prev = line
                line = re.sub(
                    r"\$\(\s*((?:sudo\s+)?(?:(?:" + _cmd_alt
                    + r")\b|\./[\w./-]+)[^()]*?)\)",
                    r"\1 command ka output", line)
            line = re.sub(
                r"`((?:sudo\s+)?(?:(?:" + _cmd_alt
                + r")\b|\./[\w./-]+)[^`]*)`",
                r"\1 command ka output", line)
        if var_ctx:
            line = re.sub(r"\$\?",
                          "pichli command ka status", line)
            line = re.sub(r"\$\$",
                          "current process ID", line)
            line = re.sub(r"\$!",
                          "background process ID", line)
            line = re.sub(r"\$-", "current shell ke flags",
                          line)
            line = re.sub(r"\$#", "argument ki ginti", line)
            line = re.sub(r"\$[@*]", "saare argument", line)
            line = re.sub(r"\$0(?!\d)", "script ka naam",
                          line)
            line = re.sub(r"\$([1-9])(?!\d)",
                          r"argument \1", line)
            line = re.sub(r"\$\{([A-Za-z_]\w*)\}",
                          r"\1 variable", line)
            line = re.sub(r"\$([A-Za-z_]\w*)",
                          r"\1 variable", line)
        if job_ctx:
            line = re.sub(r"%(\d+)\b", r"job \1", line)
        if pipe_ctx:
            prev = None
            while prev != line:
                prev = line
                line = re.sub(
                    r"\s*\|&\s*(?=(?:sudo\s+)?(?:"
                    + _cmd_alt + r")\b)",
                    " pipe error samet ", line)
                line = re.sub(
                    r"\s*\|\s*(?=(?:sudo\s+)?(?:"
                    + _cmd_alt + r")\b)",
                    " pipe ", line)
        if redirect_ctx or pipe_ctx:
            line = re.sub(r"\s*2>&1\b",
                          " error output bhi normal "
                          "output mein", line)
            line = re.sub(r"\s*1>&2\b|\s*>&2\b",
                          " output error mein", line)
            line = re.sub(r"\s*&>>\s*",
                          " saara output append redirect ",
                          line)
            line = re.sub(r"\s*&>\s*",
                          " saara output redirect ", line)
            line = re.sub(r"\s*2>>\s*",
                          " error append redirect ", line)
            line = re.sub(r"\s*2>\s*",
                          " error redirect ", line)
            line = re.sub(r"\s*>>\s*",
                          " append redirect ", line)
            line = re.sub(r"\s*<<<\s*",
                          " herestring input ", line)
            line = re.sub(r"\s*<<\s*'?(\w+)'?",
                          r" heredoc \1", line)
            line = re.sub(r"\s*>\s*",
                          " output redirect ", line)
            line = re.sub(r"\s*<\s*",
                          " input redirect ", line)
        if chain_ctx:
            prev = None
            while prev != line:
                prev = line
                line = re.sub(
                    r"\s*&&\s*(?=(?:sudo\s+)?(?:(?:"
                    + _cmd_alt + r")\b|\./[\w./-]+))",
                    ", safal ho to phir ", line)
                line = re.sub(
                    r"\s*\|\|\s*(?=(?:sudo\s+)?(?:(?:"
                    + _cmd_alt + r")\b|\./[\w./-]+))",
                    ", fail ho to phir ", line)
                line = re.sub(
                    r"\s*;\s*(?=(?:sudo\s+)?(?:(?:"
                    + _cmd_alt + r")\b|\./[\w./-]+))",
                    "; phir ", line)
        if bg_ctx:
            line = re.sub(
                r"\s*(?<![&>])&(?![&>])\s*;?\s*"
                r"(?=(?:sudo\s+)?(?:(?:" + _cmd_alt
                + r")\b|\./[\w./-]+))",
                " background mein, phir ", line)
            line = re.sub(r"\s*(?<![&>])&(?![&>])\s*$",
                          " background mein chalao", line)
        if glob_ctx or subst_ctx:
            line = re.sub(r"(?<=[\s/])\*(?=[.\s]|$)",
                          "star", line)
        return line

    text = "\n".join(_shell_line(ln)
                     for ln in text.split("\n"))
    _sym_name = {"&": "ampersand", "|": "pipe", "^": "caret"}
    text = re.sub(r"\b(ampersand|pipe|caret)\s+([&|^])"
                  r"(\s+(?:symbol|chinh))?\b",
                  lambda m: m.group(1) + (m.group(3) or "")
                  if _sym_name[m.group(2)] == m.group(1)
                  else m.group(0), text, flags=re.I)
    text = re.sub(r"\b(operator|symbol|chinh)\s+([&|^])(?![\w&|^])",
                  lambda m: m.group(1) + " " +
                  _sym_name[m.group(2)], text, flags=re.I)
    text = re.sub(r"(?<![\w&|^])([&|^])\s+(symbol|chinh)\b",
                  lambda m: _sym_name[m.group(1)] + " " +
                  m.group(2), text, flags=re.I)
    text = re.sub(r"(?<![|\d])(?<!\| )(\d+)\s+\|\s+(\d+)(?!\s*\|)",
                  r"\1 divides \2", text)
    # Akshar wala divides: "a divides b, matlab a | b" mein
    # dusra hissa "a ya b" bolta tha. Sirf usi line mein
    # badlo jismein divides/divisible shabd pehle se ho;
    # aam a | b (logic/code OR) ya hi rahe.
    def _divides_line(line):
        if not re.search(r"\b(divides|divisible)\b", line,
                         flags=re.I):
            return line
        return re.sub(
            r"(?<![\w|])([a-z]|\d+)\s*\|\s*([a-z]|\d+)"
            r"(?![\w|])", r"\1 divides \2", line)
    text = "\n".join(_divides_line(ln)
                     for ln in text.split("\n"))
    text = re.sub(r"\b(gcd|lcm|hcf)\(([^()]{1,40})\)",
                  lambda m: " ".join(m.group(1).upper()) +
                  " of " + m.group(2), text, flags=re.I)
    # max/min/det/rank/trace ke bracket bachte the (max(3, 5)
    # vaise ka vaisa), A^T transpose / A^-1 inverse mein shabd
    # dohra bolta tha, aur x^2-y / a^2-b^2 mein chipka minus
    # gayab tha (square-y). Function-naam "of" ke saath bolo,
    # dohra shabd ek karo, power ke baad wala minus bolo;
    # square-root/cube-root shabd-jod nahi phanse.
    _fn_name = {"det": "determinant", "adj": "adjoint"}
    text = re.sub(
        r"\b(max|min|det|rank|trace|adj|argmax|argmin|softmax)"
        r"\s*\(([^()]{1,40})\)",
        lambda m: _fn_name.get(m.group(1).lower(),
                               m.group(1).lower()) +
        " of " + m.group(2), text, flags=re.I)
    # Set wale brace chipak jate the: max{a, b} "maxset a, b",
    # gcd{a, b} "gcdset", span{v1, v2} "spanset" bolta tha.
    # ∃!x "exists not x" bolta tha jabki matlab exists exactly
    # one hai (! wala not niyam baad mein hai, isliye pehle
    # pakdo). tr(A)/ker(T)/im(T)/dim(V) akshar-akshar bachte
    # the aur det A / rank A / sup S / inf S bina "of" ke the.
    # max_{x} "max x" mein over gayab tha. X ~ N(mu, sigma^2)
    # "lagbhag N( mu , sigma square)" bracket samet bolta tha.
    # Space wala anupaat a : b = 3 : 4 colon samet bachta tha
    # (bina space wala pehle se banta hai); sirf barabari wala
    # poora roop ya anupaat shabd ke saath wala pakdo taaki
    # Note : ..., time 10 : 30, set {x : x > 0} aur mapping
    # f : R -> R na phansein.
    text = re.sub(r"∃\s*!", " exists exactly one ", text)
    text = re.sub(
        r"\b(max|min|gcd|lcm|hcf|span)\s*\{([^{}]{1,40})\}",
        lambda m: ((" ".join(m.group(1).upper())
                    if m.group(1).lower() in ("gcd", "lcm", "hcf")
                    else m.group(1).lower())
                   + " of " + m.group(2)), text, flags=re.I)
    _fn_name2 = {"tr": "trace", "ker": "kernel",
                 "dim": "dimension", "sup": "supremum",
                 "inf": "infimum"}
    text = re.sub(
        r"\b(tr|ker|dim|sup|inf)\s*\(([^()]{1,40})\)",
        lambda m: _fn_name2[m.group(1).lower()] + " of "
        + m.group(2), text, flags=re.I)
    # im(T) sirf chhote akshar wala image hai; bade I wala
    # Im(z) complex ka imaginary part hai (neeche banta hai),
    # re.I se woh bhi image ban jata tha.
    text = re.sub(r"\bim\s*\(([^()]{1,40})\)",
                  r"image of \1", text)
    text = re.sub(
        r"\b(det|rank|tr|dim|sup|inf)\s+([A-Z])\b",
        lambda m: {"det": "determinant", "tr": "trace",
                   "dim": "dimension", "sup": "supremum",
                   "inf": "infimum"}.get(m.group(1).lower(),
                                         m.group(1).lower())
        + " of " + m.group(2), text, flags=re.I)
    # MAX_VALUE/max_size jaise code naam subscript niyam se
    # "maximum over VALUE" bolte the (ek akshar pakad kar
    # baaki shabd chipak jata tha). Bade aksharon wala
    # MAX_<SHABD> aur angrezi naap-shabd wala max_value
    # pehchan-naam hai, ganit subscript nahi: "maximum
    # value" bolo. max_x/max_{x}/max_theta subscript hi
    # rahenge, isliye akela akshar aur greek naam nahi liye.
    _maxmin_name = {"max": "maximum", "min": "minimum",
                    "sup": "supremum", "inf": "infimum"}
    text = re.sub(
        r"\b(MAX|MIN|SUP|INF|ARGMAX|ARGMIN)"
        r"_([A-Z][A-Z0-9]{1,}(?:_[A-Z0-9]+)*)\b",
        lambda m: _maxmin_name.get(m.group(1).lower(),
                                   m.group(1).lower())
        + " " + m.group(2).replace("_", " "), text)
    text = re.sub(
        r"\b(max|min|sup|inf|argmax|argmin)_"
        r"((?:value|size|count|length|width|depth|height|weight|"
        r"age|price|score|marks?|limit|capacity|retries|retry|"
        r"temp|temperature|level|rate|amount|total|number|"
        r"items?|users?|connections?|threads?|buffer|stack|"
        r"queue|points?|percent(?:age)?|distance|speed|"
        r"voltage|current|power|pressure|rainfall|name|"
        r"salary|income|balance|quantity|volume|area|radius|"
        r"diameter|time|duration|delay|timeout|attempts?)s?)"
        r"(?![A-Za-z])",
        lambda m: _maxmin_name.get(m.group(1).lower(),
                                   m.group(1).lower())
        + " " + m.group(2).lower(), text, flags=re.I)
    text = re.sub(
        r"\b(max|min|sup|inf|argmax|argmin)"
        r"\s*_\s*(?:\{([^{}]{1,30})\}|([A-Za-z]))",
        lambda m: {"max": "maximum", "min": "minimum",
                   "sup": "supremum", "inf": "infimum"}.get(
                       m.group(1).lower(), m.group(1).lower())
        + " over " + (m.group(2) or m.group(3)), text,
        flags=re.I)
    text = re.sub(r"~\s*N\s*\(([^(),]{1,30}),\s*([^()]{1,30})\)",
                  r" normal distribution, mean \1, variance \2",
                  text)
    text = re.sub(r"\bN\s*\(\s*0\s*,\s*1\s*\)",
                  "standard normal distribution", text)
    for _dist, _dist_name in (("Bin", "binomial"),
                              ("Poisson", "Poisson"),
                              ("Bernoulli", "Bernoulli"),
                              ("Uniform", "uniform"),
                              ("Exp", "exponential")):
        text = re.sub(r"~\s*" + _dist + r"\s*\(([^()]{1,40})\)",
                      " " + _dist_name + " distribution of "
                      + r"\1", text)
    _op = r"(?:[A-Za-z]|\d+(?:\.\d+)?)"
    text = re.sub(r"\b(" + _op + r")\s+:\s+(" + _op + r")"
                  r"\s*=\s*(" + _op + r")\s+:\s+(" + _op + r")\b",
                  r"\1 anupaat \2 barabar \3 anupaat \4", text)
    text = re.sub(r"\b(" + _op + r")\s+:\s+(" + _op + r")"
                  r"\s+(?:anupaat|ratio)\b",
                  r"\1 anupaat \2", text, flags=re.I)
    text = re.sub(r"\b(transpose|inverse|complement)\s+\1\b",
                  r"\1", text, flags=re.I)
    text = re.sub(r"([A-Za-z0-9\)])\s*\^\s*(\d+)\s*-\s*([A-Za-z])",
                  r"\1^\2 minus \3", text)
    # Ganit wala khada chinh "|" galat bolta tha: conditional
    # probability P(A|B) "P(A ya B)" aur set-builder {x | x > 0}
    # "x ya x bada hai 0" banta tha, jabki matlab "given" aur
    # "jahan" (such that) hai. E[X|Y] bhi conditional expected
    # value hai. Ye array-index niyam se pehle pakdo warna
    # E[...] index ban jata hai. Bitwise a | b, logical x || y,
    # mod |x|, table wali | Name | line aur dict comprehension
    # {x: x*x} nahi phanste; colon wala set tabhi jab aage
    # tulna wala chinh ho.
    for _ in range(2):
        text = re.sub(r"\b(P|Pr)\(([^()|]{1,60})\|([^()]{1,60})\)",
                      r"\1 of \2 given \3", text)
    text = re.sub(r"\bE\[([^\[\]|]{1,60})\|([^\[\]]{1,60})\]",
                  r"expected value of \1 given \2", text)
    # P(A and B) / Pr(X>5) ke bracket bachte the (P(A and B,
    # jaisa toota roop banta tha); P of ... bolo. P(n, r)
    # combinatorics wala roop baad ke niyam ke liye bacha rakho.
    def _prob_repl(match):
        inner = match.group(2).strip()
        if re.fullmatch(r"(?:n|N|\d+)\s*,\s*(?:r|k|R|K|\d+)"
                        r"(?:\s*[-+]\s*(?:r|k|R|K|\d+))?",
                        inner):
            return match.group(0)
        return match.group(1) + " of " + inner
    text = re.sub(r"\b(P|Pr)\(([^()]{1,60})\)", _prob_repl, text)
    # C(n, n-r) generic function niyam se "C of n,n minus r"
    # ban jata tha (combinatorics niyam se pehle hi); yahin
    # n C n minus r banao. P(A, B) probability nahi phansta:
    # pehla arg n/ank hi ho.
    def _comb_early_repl(m):
        arg2 = re.sub(r"\s*-\s*", " minus ", m.group(3))
        arg2 = re.sub(r"\s*\+\s*", " plus ", arg2)
        return "%s %s %s" % (m.group(2), m.group(1),
                             arg2.strip())
    text = re.sub(r"\b([CP])\(\s*(n|N|\d+)\s*,\s*"
                  r"((?:n|N|r|k|R|K|\d+)(?:\s*[-+]\s*"
                  r"(?:n|N|r|k|R|K|\d+))?)\s*\)",
                  _comb_early_repl, text)
    # E[X] index ban jata tha aur Var(X)/Cov(X, Y) bracket
    # samet bachte the; expected value / variance / covariance
    # bolo. arr[0] jaise aam index nahi phanste.
    text = re.sub(r"\bE\[([^\[\]]{1,60})\]",
                  r"expected value of \1", text)
    text = re.sub(r"\bVar\(([^()]{1,60})\)",
                  r"variance of \1", text)
    text = re.sub(r"\bCov\(([^()]{1,60})\)",
                  r"covariance of \1", text)
    # Stats/complex ke baaki function naam bracket samet
    # bachte the: Corr(X, Y) "Corr of", SD(X) "SD of",
    # Re(z) "Re of", Im(z) "image of" (linear algebra wala
    # im(T) se takraav), arg(z)/conj(z) vaise ke vaise.
    # Im sirf bade I wala (im(T) image hi rahe), SD sirf
    # bracket wala (akela SD card bhi hota hai), argparse
    # mein arg ke turant baad bracket nahi hota.
    text = re.sub(r"\b[Cc]orr\(([^()]{1,60})\)",
                  r"correlation of \1", text)
    text = re.sub(r"\b(?:SD|Std\s?Dev)\(([^()]{1,60})\)",
                  r"standard deviation of \1", text)
    text = re.sub(r"\bRe\(([^()]{1,60})\)",
                  r"real part of \1", text)
    text = re.sub(r"\bIm\(([^()]{1,60})\)",
                  r"imaginary part of \1", text)
    text = re.sub(r"\barg\(([^()]{1,60})\)",
                  r"argument of \1", text)
    text = re.sub(r"\bconj\(([^()]{1,60})\)",
                  r"conjugate of \1", text)
    text = re.sub(r"\{\s*([A-Za-z](?:\s*,\s*[A-Za-z])*)\s*\|\s*",
                  r"\1 jahan ", text)
    text = re.sub(r"\{\s*([A-Za-z](?:\s*,\s*[A-Za-z])*)\s*:\s*"
                  r"(?=[^}]*?(?:<=|>=|!=|<|>|∈))",
                  r"\1 jahan ", text)
    # Rasayan mein log[H+] ka bracket concentration hai, array
    # index nahi: "log index aitch plus" banta tha. log/ln ke
    # turant baad wala [...] concentration bolo; arr[0] jaise
    # aam index aur log(x) bracket nahi phanste.
    text = re.sub(r"\b(log|ln)\s*\[([^\[\]]{1,30})\]",
                  r"\1 concentration of \2", text, flags=re.I)
    # Rasayan ke baaki concentration bracket bhi gayab/index
    # bante the: Ka = [H+][A-]/[HA] sirf "aitch plus A minus
    # by HA", rate = k[A][B] "k index A index B" aur
    # Kc = [NH3]^2/([N2][H2]^3) mein bracket kho jata tha.
    # Sirf pakke rasayan sandarbh pakdo: chipke hue bracket,
    # k ke baad wale, ghaat (power) ya bhaag (/) ke saath
    # wale, aur barabar ke paas wale ion. Bade akshar se
    # shuru hone wala andar ka hissa hi rasayan maano;
    # matrix[i][j], arr[0], grid[X][Y], list [1, 2, 3] aur
    # E[X] (upar pakda gaya) nahi phanste. Ek-akshar anion
    # ka minus aur HA jaise chipke naam yahin khol do, warna
    # bracket hatne ke baad ve vaise ke vaise reh jate hain.
    # Upar wala formula niyam [H+] ko [aitch plus] aur
    # [NH3] ko [en aitch 3] pehle hi bana deta hai, isliye
    # bole hue roop (aitch/en/ess/kay/eff + ank/plus/minus)
    # bhi rasayan maano.
    _chem = (r"(?:[A-Z][A-Za-z0-9]*|aitch|en|ess|kay|eff)"
             r"(?: (?:[A-Za-z]|aitch|en|ess|kay|eff|\d+|"
             r"plus|minus))*[+-]?")

    def _conc(inner):
        if re.fullmatch(r"[A-Z]-", inner):
            inner = inner[0] + " minus"
        elif re.fullmatch(r"[A-Z]{2}", inner):
            inner = inner[0] + " " + inner[1]
        return "concentration of " + inner

    def _conc_pair(match):
        spoken = " guna ".join(
            _conc(inner) for inner in
            re.findall(r"\[(" + _chem + r")\]", match.group(2)))
        if match.group(1):
            return match.group(1) + " guna " + spoken
        return spoken

    text = re.sub(r"(?<![A-Za-z0-9_])(\bk)?((?:\[" + _chem +
                  r"\]){2,3})", _conc_pair, text)
    text = re.sub(r"\bk\[(" + _chem + r")\](?=\s*\^)",
                  lambda m: "k guna " + _conc(m.group(1)), text)
    text = re.sub(r"(?<![A-Za-z0-9_])\[(" + _chem +
                  r")\](?=\s*(?:\^|/))",
                  lambda m: _conc(m.group(1)), text)
    # Bhaag ka slash chipka reh jaane par baad wala niyam
    # use gira deta tha (Ka mein "by" gayab tha), isliye
    # yahin "by" likh do.
    text = re.sub(r"(/\s*(\()?\s*)\[(" + _chem + r")\]",
                  lambda m: " by " + ("(" if m.group(2) else "")
                  + _conc(m.group(3)), text)
    text = re.sub(r"(?<![A-Za-z0-9_])\[(" + _chem +
                  r"(?:[+-]| plus| minus))\](?=\s*=)",
                  lambda m: _conc(m.group(1)), text)
    text = re.sub(r"(=\s*)\[(" + _chem +
                  r"(?:[+-]| plus| minus))\]"
                  r"(?![A-Za-z0-9\[(])",
                  lambda m: m.group(1) + _conc(m.group(2)), text)
    # Bhaag wale hisse ke aas-paas ka bracket bachta tha:
    # Kc mein "by ( concentration of en 2 ... cube)".
    text = re.sub(r"\(\s*(concentration of [^()]{1,80}?)\)",
                  r"\1", text)
    text = re.sub(r"(?<![A-Za-z0-9_])\[([A-Z])\]"
                  r"(?=\s*=\s*[\d.])",
                  lambda m: _conc(m.group(1)), text)
    # Code ke khaali brace "empty set" bante the: if (x) {}
    # else {}, try {}, function solve() {}, class Student {}
    # sab mein ganit wala matlab galat tha. Bracket-band ya
    # code-shabd ke baad wala {} chup-chaap hatao; A = {}
    # aur set wala {} neeche empty set hi rahega. Arrow
    # function ka => "isliye" banta tha, use arrow bolo.
    text = re.sub(r"(\))\s*=>\s*\{\s*\}", r"\1 arrow", text)
    text = re.sub(r"=>\s*\{\s*\}", "=>", text)
    text = re.sub(r"(\))\s*=>", r"\1 arrow", text)
    text = re.sub(r"(\))\s*\{\s*\}", r"\1", text)
    text = re.sub(r"\b(else|try|finally|do)\s*\{\s*\}",
                  r"\1", text)
    text = re.sub(r"\b(class|struct|interface|enum|union)\s+"
                  r"([A-Za-z_]\w*)\s*\{\s*\}", r"\1 \2", text)
    # Code array initializer ganit wala set banta tha:
    # int[] arr = {1, 2, 3} "int arr barabar set 1, 2, 3",
    # String[] args mein [] gayab, int arr[5] "index 5" banta
    # tha. Type ke saath wala [] "array" bolo, size wala
    # declaration "size" bolo; A = {1, 2, 3} set aur
    # arr[0] index vaise hi rahenge (type shabd nahi hai).
    _arr_type = (r"(?:unsigned\s+(?:int|long|char)|int|float|"
                 r"double|char|long|short|byte|boolean|bool|"
                 r"String|string)")
    text = re.sub(r"\b(" + _arr_type + r")\s*\[\s*\]\s+"
                  r"([A-Za-z_]\w*)\s*=\s*\{([^{}]*)\}",
                  r"\1 array \2 barabar \3", text)
    text = re.sub(r"\b(" + _arr_type + r")\s+"
                  r"([A-Za-z_]\w*)\s*\[\s*\]\s*=\s*\{([^{}]*)\}",
                  r"\1 array \2 barabar \3", text)
    text = re.sub(r"\b(" + _arr_type + r")\s+"
                  r"([A-Za-z_]\w*)\s*\[\s*(\d+)\s*\]\s*"
                  r"=\s*\{([^{}]*)\}",
                  r"\1 array \2 size \3 barabar \4", text)
    text = re.sub(r"\b(" + _arr_type + r")\s*\[\s*\]\s+"
                  r"([A-Za-z_]\w*)", r"\1 array \2", text)
    text = re.sub(r"\b(" + _arr_type + r")\s+"
                  r"([A-Za-z_]\w*)\s*\[\s*(\d+)\s*\]"
                  r"(?=\s*(?:[;,\)]|$))",
                  r"\1 array \2 size \3", text)
    text = re.sub(r"\b(" + _arr_type + r")\s+"
                  r"([A-Za-z_]\w*)\s*\[\s*\]"
                  r"(?=\s*(?:[;=,\)]|$))",
                  r"\1 array \2", text)
    # Code literal ka suffix ikai banta tha: long n = 100L
    # "100 litre", float pi = 3.14f chipka rehta tha. Sirf
    # barabar/bracket/comma ke baad aur ; , ) aadi se pehle
    # wala suffix alag bolo; 100L paani (litre) nahi phansta.
    # Suffix ko akshar-naam se bolo, warna "100 L" aage
    # litre wale ikai niyam mein phans jata hai.
    _suffix_words = {"L": "ell", "LL": "ell ell",
                     "UL": "yoo ell", "ULL": "yoo ell ell",
                     "u": "yoo", "f": "eff", "F": "eff"}
    # MAC ka aakhri joda 5F colon ke baad hone se float
    # suffix ban jata tha (0A:1B:2C:3D:4E:5F toot gaya);
    # colon se pehle hex-joda ho to ye MAC hai, suffix nahi.
    text = re.sub(r"((?<![0-9A-Fa-f]{2}):\s*|[=(,]\s*"
                  r"|\breturn\s+)"
                  r"(\d+(?:\.\d+)?)(ULL|UL|LL|L|u|f|F)"
                  r"(?=\s*(?:[;,\]\)+\-*/]|$))",
                  lambda m: (m.group(1) + m.group(2) + " "
                             + _suffix_words[m.group(3)]),
                  text)
    # Python dunder naam ka matlab kho jata tha:
    # __name__ == "__main__" sirf "name double equal main",
    # __init__ sirf "init" banta tha. Sirf jaane-maane dunder
    # naam "dunder ..." bolo; __important__ markdown bold
    # vaise hi rahega.
    text = re.sub(r"__(name|main|init|str|repr|len|add|sub|"
                  r"mul|eq|lt|gt|le|ge|ne|file|doc|all|"
                  r"version|dict|class|new|call|getitem|"
                  r"setitem|iter|next|enter|exit|bool|int|"
                  r"float|hash|contains)__\b",
                  r"dunder \1", text)
    # Regex quantifier set ban jata tha: a{2,3} "aset 2,3",
    # a{3} sirf "a 3", a{2,} "a 2," aur (ab){2} / \d{4} mein
    # brace gayab. Naam/bracket se chipka {n} "n baar",
    # {n,m} "n se m baar", {n,} "n ya zyada baar" bolo.
    # Set A = {1,2} (barabar/space ke baad), superscript
    # x^{2} aur subscript a_{1} nahi phanste.
    def _quantifier_words(match):
        low, high = match.group(1), match.group(2)
        if high is None:
            return " kul " + low + " baar"
        if high == "":
            return " kul " + low + " ya zyada baar"
        return " kul " + low + " se " + high + " baar"
    text = re.sub(r"(?<=[A-Za-z0-9\)\]])\{(\d+)(?:,(\d*))?\}",
                  _quantifier_words, text)
    # Regex character class ka bracket gayab aur dash minus/
    # power banta tha: [a-z] "a minus z", [a-zA-Z] chipka
    # "a minus zA-Z", [^0-9] "power 0 se 9". Range ko
    # "a se z tak" bolo, ^ wala "ke alawa". Interval
    # [0,1] (comma wala) aur index arr[0] nahi phanste.
    def _char_class_words(match):
        # arr[n-1] / dp[i-1][j-1] index hai, character
        # class nahi: akela range naam se chipka ya
        # naam-[...] chain ke baad ho to chhodo, index
        # niyam "index n minus 1" bolega. a[n-m] aur
        # x[a-z] bhi index-ghataav hain ("an se m tak"
        # banta tha). Space wala [a-z] / [0-9] aur akela
        # [n-1] class hi rahenge.
        inner = match.group(2)
        if re.fullmatch(r"[A-Za-z0-9]-[A-Za-z0-9]", inner):
            before = match.string[:match.start()]
            if re.search(r"[A-Za-z_]\w*$", before) or \
                    re.search(r"[A-Za-z_]\w*(?:\[[^\]]*\])+$",
                              before):
                return match.group(0)
        ranges = re.findall(r"([A-Za-z0-9])-([A-Za-z0-9])",
                            match.group(2))
        spoken = ", ".join(a + " se " + b + " tak"
                           for a, b in ranges)
        if match.group(1):
            return spoken + " ke alawa"
        return spoken
    text = re.sub(r"\[(\^?)((?:[A-Za-z0-9]-[A-Za-z0-9])+)\]",
                  _char_class_words, text)
    # Comprehension ke bracket gayab ho jate the: [x for x in
    # range(10)] sirf "x for x in range of 10", {x % 3 for x
    # in nums} aur {k: v for k, v in items} mein bhi bracket/
    # matlab kho jata tha aur dict wale mein colon bachta tha.
    # Bracket ke andar "for <naam> in" ho tabhi list/set/
    # dictionary comprehension bolo; dict wale pehle colon ko
    # "colon" bolo. Set {1, 2}, dict {"a": 1}, index arr[0],
    # interval [0, 1] aur set-builder {x | x > 0} nahi
    # phanste. Generator (x*x for x in nums) mein bracket se
    # pehle wala hissa ek hi token ho tabhi bolo, taaki
    # "(books for students in school)" jaisi prose na phanse.
    def _dict_comp_words(match):
        inner = match.group(1)
        # {'a': [x for x in nums]} dict comprehension nahi
        # hai — quote wali key ke baad list comprehension
        # value hai; use vaise hi chhodo, andar wali list
        # comprehension aur bahar wala dict apne niyam se
        # banege.
        if re.match(r"\s*(['\"])[^'\"]+\1\s*:\s*\[", inner):
            return match.group(0)
        inner = re.sub(r"\s*:\s*", " colon ", inner, count=1)
        return "dictionary comprehension " + inner
    text = re.sub(r"\{([^{}]{1,140}?\bfor\s+[A-Za-z_]"
                  r"[\w,\s]*?\s+in\b[^{}]{0,140}?)\}",
                  lambda m: _dict_comp_words(m)
                  if ":" in m.group(1).split(" for ")[0]
                  else "set comprehension " + m.group(1), text)
    text = re.sub(r"\[([^\[\]]{1,160}?\bfor\s+[A-Za-z_]"
                  r"[\w,\s]*?\s+in\b[^\[\]]{0,160}?)\]",
                  r"list comprehension \1", text)
    def _gen_comp_words(match):
        left, var = match.group(1), match.group(2)
        if not (re.search(r"\b" + re.escape(var) + r"\b", left)
                or re.search(r"[*+/%.\d_]", left)):
            return match.group(0)
        return (" generator comprehension " + left + " for "
                + var + match.group(3))
    text = re.sub(r"\(([^\s()]{1,40})\s+for\s+([A-Za-z_]\w*)"
                  r"([\w,\s]*?\s+in\b[^()]{0,120}?)\)",
                  _gen_comp_words, text)
    # Set literal ke brace gayab ho jate the: A = {1, 2, 3}
    # sirf "1, 2, 3" aur A = {} sirf "A barabar" banta tha.
    # Comma wale ank/akshar set ko "set ..." bolo, khaali {}
    # ko "empty set"; pehle se "set" shabd ho to dohra mat
    # bolo. Dict {"a": 1}, set-builder {x | x > 0} (upar
    # pakda gaya) aur ek-akshar placeholder {name} nahi
    # phanste.
    # Quote wala set {'a', 'b'} bhi "set ..." bolo aur
    # quote hatao; ek-akshar placeholder {name} (bina
    # comma/quote/ank wala akela shabd) nahi phansta, aur
    # dict {'a': 1} colon ki wajah se pattern se hi bahar
    # rehta hai.
    # Set ke andar walrus/operator wala item ho to "set"
    # shabd gayab ho jata tha: {(v := x), 3} sirf "v walrus
    # assignment x, 3", {a + b, 3} sirf "a plus b, 3",
    # {-1, 2} aur {x * 2, y} bhi — item ek-shabd wala hi
    # pakda jata tha. Ab har hissa jaancho: aam item, quote,
    # minus ank, "naam walrus assignment ..." ya do chhote
    # hisso ke beech bola hua operator (plus/guna/aadi) ho
    # tabhi "set ..." bolo. Dict (colon), comprehension
    # (for), placeholder {name} aur formula {x + y} (bina
    # comma, operator wala akela) nahi phanste.
    def _set_item(part):
        if re.fullmatch(r"(?:star )?(?:'[^']+'|\"[^\"]+\"|"
                        r"[A-Za-z0-9]+|-?\d+(?:\.\d+)?)", part):
            return True
        if re.fullmatch(r"[A-Za-z_]\w* walrus assignment "
                        r"[A-Za-z0-9_][\w ()]*", part):
            return True
        return bool(re.fullmatch(
            r"-?[A-Za-z0-9_]+\s*(?:\+|-|\*|/|%|plus|minus|"
            r"guna|bhaag|modulo|power)\s*-?[A-Za-z0-9_]+",
            part))
    def _set_repl(match):
        body = match.group(1).strip()
        if ":" in body or re.search(r"\bfor\b", body):
            return match.group(0)
        parts = _split_top(body)
        if not parts or not all(_set_item(p) for p in parts):
            return match.group(0)
        if len(parts) == 1 and "'" not in body \
                and '"' not in body \
                and not body.isdigit() \
                and "walrus assignment" not in body \
                and not body.startswith("star "):
            return match.group(0)
        return "set " + body.replace("'", "").replace(
            '"', "").strip()
    # Brace wala ank-exponent/subscript set ban jata tha:
    # 2^{10} "2 power set 10", x^{2} "x power set 2",
    # a_{10} "a set 10", x_{1} + x_{2} dono "set" bolta tha,
    # kyunki akela ank wala {10} neeche set niyam pakad leta
    # hai aur asli ^{...} power niyam bahut baad mein hai.
    # ^ ya _ ke turant baad wala ank-brace power/subscript
    # hi hai, set nahi; use set niyam se pehle shabdon mein
    # badlo. A = {10} aur {1, 2, 3} asli set hi rahenge
    # (unke pehle ^/_ nahi hai), x^{-1}/x^{1/2}/a_{n+1}
    # pehle se sahi the, woh is ank-only roop mein nahi aate.
    text = re.sub(r"\^\s*\{\s*(\d+(?:\.\d+)?)\s*\}",
                  r" power \1 ", text)
    text = re.sub(r"_\s*\{\s*(\d+(?:\.\d+)?)\s*\}",
                  r" \1 ", text)
    text = re.sub(r"(?<!set )\{\s*([^{}]{1,140}?)\s*\}",
                  _set_repl, text)
    # Dict literal ke brace gayab aur quote/colon bachte the:
    # {'a': 1, 'b': 2} sirf "'a': 1, 'b': 2" banta tha, aur
    # empty dict {} "empty set" ban jata tha. Key: value jode
    # wale brace ko "dictionary key colon value" bolo, quote
    # hatao; pehle se dict/dictionary shabd ho to dohra mat
    # bolo. Set {1, 2}, set-builder {x | x > 0}, placeholder
    # {name} aur ratio {3:2} (bina space/quote wala ank joda)
    # nahi phanste. Nested dict {'a': {'b': 1}} mein andar
    # wala pehle badalta hai, bahar wala quote/colon samet
    # bachta tha; tuple-key {(1, 2): 'a'} mein tuple ke baad
    # colon/quote bachte the. Isliye niyam paanch baar chalao
    # (har chakkar ek gehrai khulta hai; chaar-paanch level
    # wala nested dict bhi pakdega) aur key/value mein bole
    # hue tuple/dictionary roop bhi sambhalo. List/set value
    # {'a': [1, 2], 'b': {3, 4}} ke andar wale comma par
    # joda toot jata tha aur quote/colon bachte the, isliye
    # value mein kaccha [...] aur bola hua "set ..." roop
    # bhi rakho; [...] ko "list ..." bolo, khaali [] ko
    # "empty list".
    def _dict_words(prefix, inner):
        inner = inner.replace("'", "").replace('"', "")

        def _list_words(match):
            body = match.group(1).strip()
            if not body:
                return "empty list"
            # List ke andar wala khaali {} khaali dictionary
            # hai (upar blanket niyam use "empty set" bana
            # chuka hota hai); colon ke baad wala dict-value
            # wala "empty set" barkarar rehta hai.
            body = re.sub(r"(?<!colon )\bempty set\b",
                          "empty dictionary", body)
            return "list " + body
        # Dict value list-of-lists ho to har star ka "list"
        # bolo: {'a': [[1], [2]]} pehle "'a': list list 1,
        # list 2" banta tha (dictionary/colon gayab, quote
        # bacha) kyunki _pair value mein sirf ek-star [...]
        # tha aur yahan bhi andar wala hi khulta tha.
        def _nested_words(match):
            parts = []
            for body in re.findall(r"\[([^\[\]{}]*)\]",
                                   match.group(1)):
                body = body.strip()
                parts.append("empty list" if not body
                             else "list " + body)
            return "list " + ", ".join(parts)
        for _ in range(3):
            inner = re.sub(r"\[(\s*\[[^\[\]{}]*\]\s*"
                           r"(?:,\s*\[[^\[\]{}]*\]\s*)*)\]",
                           _nested_words, inner)
            inner = re.sub(r"\[([^\[\]{}]*)\]", _list_words,
                           inner)
            if "[" not in inner:
                break
        # Dict value nested tuple ho to bahar wale bracket
        # bach jate the: {'a': ((1, 2), (3, 4))} mein andar
        # wale tuple bol diye jate the par bahar wala
        # "(tuple 1, 2, tuple 3, 4)" reh jata tha. Bracket
        # hata kar bahar wala "tuple" bhi bolo.
        def _paren_tuple(match):
            body = match.group(1).strip().rstrip(",").strip()
            if "tuple " in body or "," in body:
                return "tuple " + body
            return match.group(0)
        inner = re.sub(r"\(([^()]*)\)", _paren_tuple, inner)
        inner = re.sub(r"\s*:\s*", " colon ", inner)
        if prefix:
            return prefix + " " + inner
        return "dictionary " + inner
    # Compact JSON/object {"name":"Ankit","age":21} aur
    # {debug:false} mein colon ke baad space nahi hota,
    # isliye quoted/naam wali key par space lazmi mat
    # rakho; ank wali key {3:2} ratio aur {12:30} samay
    # hi rahe, isliye unpar space wali shart barkarar.
    _pair = (r"(?:double star [A-Za-z_]\w*"
             r"|(?:(?:'[^']+'|\"[^\"]+\"|[A-Za-z_]\w*)"
             r"\s*:\s*"
             r"|(?:tuple [^:,{}]+(?:\s*,\s*[^:,{}]+?)+"
             r"|\d+)\s*:\s+)"
             r"(?:\([^,{}()]+(?:\s*,\s*[^,{}()]+?)*\s*,?\s*\)"
             r"|tuple [^,{}]+(?:\s*,\s*[^,{}]+?)+"
             r"|dictionary [^,{}]+(?:\s*,\s*[^,{}]+?)+"
             r"|set [^,{}]+(?:\s*,\s*[^,{}]+?)+"
             r"|\[\s*(?:\[[^\[\]{}]*\]"
             r"|\[\s*\[[^\[\]{}]*\]\s*\])\s*"
             r"(?:,\s*(?:\[[^\[\]{}]*\]"
             r"|\[\s*\[[^\[\]{}]*\]\s*\])\s*)*\]"
             r"|\[\s*(?:\[[^\[\]{}]*\]|[^,\[\]{}]+?)"
             r"(?:\s*,\s*(?:\[[^\[\]{}]*\]"
             r"|[^,\[\]{}]+?))*\s*\]"
             r"|\[[^\[\]{}]*\]"
             r"|'[^']+'|\"[^\"]+\"|[^,{}]+?))")
    # Dict ke andar khaali {} value par poora dict toot jata
    # tha: {'a': {}} sirf "'a': empty set" banta tha
    # (dictionary/colon gayab, quote bacha). Khaali brace ko
    # dict chakkar se pehle "empty set" karo; dict/dictionary
    # shabd ke baad wala {} "empty dictionary" hi rahe.
    # JSON/object sandarbh mein {} empty set nahi,
    # empty dictionary/object hai.
    text = re.sub(r"\b(JSON|object)(\s+hai)?\s*\{\s*\}",
                  r"\1 empty dictionary", text, flags=re.I)
    text = re.sub(r"(?<!dict )(?<!dictionary )\{\s*\}",
                  "empty set", text)
    for _ in range(5):
        text = re.sub(r"\b(dict|dictionary)(?:\s+hai)?\s*"
                      r"\{\s*(" + _pair +
                      r"(?:\s*,\s*" + _pair + r")*)\s*\}",
                      lambda m: _dict_words(m.group(1), m.group(2)),
                      text, flags=re.I)
        text = re.sub(r"\{\s*(" + _pair +
                      r"(?:\s*,\s*" + _pair + r")*)\s*\}",
                      lambda m: _dict_words(None, m.group(1)), text)
    text = re.sub(r"\b(?:empty\s+)?(?:dict|dictionary)\s*"
                  r"\{\s*\}", "empty dictionary", text,
                  flags=re.I)
    text = re.sub(r"(?<!set )\{\s*\}", "empty set", text)
    # Saada list literal ka bracket gayab ho jata tha:
    # nums = [1, 2, 3] sirf "nums barabar 1, 2, 3",
    # names = ['Ankit', 'Ravi'] mein quote bachte the,
    # x = [] mein khaali list hi gayab thi aur matrix
    # [[1, 2], [3, 4]] chapta ho jata tha. Sirf pakke code
    # sandarbh mein "list ..." bolo: barabar/return/bracket/
    # comma/colon/operator/in ke baad wala [...] (comma ya
    # quote wala, ya khaali). Index arr[0], type int[],
    # interval (upar badal chuka), pages [5, 6] / Section [3]
    # jaisi prose aur "list [1, 2, 3]" (dohra shabd) nahi
    # phanste. Nested list ke liye chaar chakkar (andar wala
    # pehle khulta hai). String literal s = 'hello' ke quote
    # bhi barabar/return ke baad hatao; aam uddharan nahi
    # phansta.
    def _list_literal_words(match):
        body = match.group(2).strip()
        body = body.replace("'", "").replace('"', "")
        # List ke andar wala khaali {} khaali dictionary hai
        # (upar blanket niyam use "empty set" bana chuka hota
        # hai); colon ke baad wala dict-value wala "empty
        # set" barkarar rehta hai.
        body = re.sub(r"(?<!colon )\bempty set\b",
                      "empty dictionary", body)
        if not body:
            return match.group(1) + "empty list"
        return match.group(1) + "list " + body
    # List ke andar ek-item wali liston ka "list" shabd
    # gayab tha: [[1], [2], [3]] sirf "1 , 2 , list 3"
    # (aakhri wala hi bachta tha, kyunki beech wale ke
    # baad band bracket nahi aata), [[[1]], [[2]]] aur
    # {'a': [[1], [2]]} bhi toote hue the. Pakke code
    # sandarbh (barabar/return/bracket/comma/quote-colon)
    # mein poori list-of-lists pehle kholo; andar ka har
    # hissa ank/quote/chhota naam/True/None jaisa code
    # ho tabhi, bade-naam prose jode ([[Delhi], [India]])
    # aur Note: [[1], [2]] jaisi prose nahi phansti.
    def _nested_list_words(match):
        bodies = re.findall(r"\[([^\[\]{}]*)\]", match.group(2))
        # Ek-item wali andar ki list mein call wala item
        # ([[f(x)], [g(y)]]) bhi "list" gayab kar deta tha,
        # kyunki atom mein call nahi tha; chhote naam wala
        # call (kwarg/nested call samet) bhi code atom hai.
        _arg = (r"(?:[a-z_]\w*\s*=\s*)?"
                r"(?:'[^']*'|\"[^\"]*\"|-?\d[\d.]*"
                r"|True|False|None"
                r"|[a-z_]\w*(?:\([^()]*\))?)")
        atom = (r"(?:star )?(?:'[^']*'|\"[^\"]*\"|-?\d[\d.]*"
                r"|True|False|None"
                r"|[a-z_]\w*\((?:\s*" + _arg +
                r"(?:\s*,\s*" + _arg + r")*\s*)?\)"
                r"|[a-z_]\w*)")
        spoken = []
        for body in bodies:
            body = body.strip()
            if not body:
                spoken.append("empty list")
            elif re.fullmatch(atom + r"(?:\s*,\s*" + atom + r")*",
                              body):
                spoken.append("list " + body.replace("'", "")
                              .replace('"', ""))
            else:
                return match.group(0)
        return match.group(1) + "list " + ", ".join(spoken)
    for _ in range(3):
        text = re.sub(
            r"(^|=\s*|\(\s*|,\s*|\[\s*|[+\-*]\s*"
            r"|\breturn\s+|\bin\s+|['\"]\s*:\s*)"
            r"\[(\s*\[[^\[\]{}]*\]\s*"
            r"(?:,\s*\[[^\[\]{}]*\]\s*)*)\]"
            r"(?![A-Za-z0-9_])",
            _nested_list_words, text)
    for _ in range(4):
        text = re.sub(
            r"(^|=\s*|\(\s*|,\s*|\[\s*|[+\-*]\s*"
            r"|\breturn\s+|\bin\s+)"
            r"\[([^\[\]{}]*)\](\s*[\])])?"
            r"(?![A-Za-z0-9_])",
            lambda m: _list_literal_words(m) + (m.group(3) or "")
            if (not m.group(2).strip()
                or "," in m.group(2)
                or "'" in m.group(2) or '"' in m.group(2)
                or m.group(1).strip() in ("=", "return")
                or m.group(3))
            else m.group(0),
            text)
    # Dusri string literal ke quote bachte the: barabar ke
    # baad wali pehli string ke quote to hat-te the, lekin
    # `name = "Ankit" + " Gupta"`, `result = "pass" if ok
    # else "fail"`, `x = "a" or "b"`, `print("a" + "b")`
    # aur `x = ("hello")` mein baad wale quote vaise ke
    # vaise rehte the; khaali string `x = ""`/`return ""`
    # bhi quote samet bachti thi aur `x = " "` gayab ho
    # jati thi. Ab operator/else/or/not/bracket ke baad
    # wali string ke quote bhi hatao, lekin sirf tab jab
    # usi line mein pehle code sandarbh (=, return, print()
    # ho — prose ke uddharan ('Choose "yes" or "no"',
    # 'Add "salt" + "pepper"') nahi phanste. Khaali ko
    # "empty string" aur sirf-space ko "space string" bolo.
    def _string_literal_words(match):
        prefix, inner = match.group(1), match.group(3)
        if prefix.strip() not in ("=", "return", "==", "!="):
            line_start = text.rfind("\n", 0, match.start()) + 1
            before = text[line_start:match.start()]
            if "=" not in before and "return " not in before \
                    and "print(" not in before \
                    and not re.search(
                        r"\b(?:print|assert|raise)\s*$", before) \
                    and "assert " not in before:
                return match.group(0)
        if not inner:
            spoken = "empty string"
        elif not inner.strip():
            spoken = "space string"
        else:
            spoken = inner.strip()
        return prefix + spoken
    text = re.sub(
        r"(=\s*|\breturn\s+|\+\s*|\*\s*|\belse\s+|\bor\s+"
        r"|\bnot\s+|\(\s*|==\s*|!=\s*)(['\"])([^'\"]{0,60})\2",
        _string_literal_words, text)
    # Ek-akshar anion ka minus gayab rehta tha: [A-] sirf
    # "A-" banta tha jabki Cl-/OH- sahi "minus" bolte hain.
    # Sirf bracket wala ya "ion" se pehle wala roop pakdo;
    # A- grade aur X-ray jaise hyphen nahi phanste.
    text = re.sub(r"\[([A-Z])-\]", r"\1 minus", text)
    text = re.sub(r"\b([A-Z])-(\s+ion\b)", r"\1 minus\2", text)
    # Array index ka bracket aakhir mein gayab ho jata tha:
    # arr[0] sirf "arr 0", matrix[i][j] "matrix i j" aur slice
    # s[1:3] "s 1:3" banta tha — index ka matlab hi kho jata tha.
    # Naam se chipka [...] "index" bolo, lagatar bracket har ek
    # ke liye; slice ka colon "se" bane (khaali taraf shuru/
    # aakhir). Space wala list [1, 2, 3], x = [1,2] list literal,
    # khaali int[] aur checkbox - [x] nahi phanste. Andar ke
    # + / - jaise chinh baad wale niyam shabdon mein badalte hain.
    def _index_words(match):
        spoken = [match.group(1)]
        for inner in re.findall(r"\[([^\[\]]{1,40})\]", match.group(2)):
            inner = inner.strip()
            # Index ke andar hyphen ghataav hai, range nahi:
            # arr[1-n]/arr[10-20]/a[len-1]/arr[len(arr)-1]
            # mein hyphen vaise ka vaisa ya "10 se 20" banta
            # tha (baad wala range niyam). Operand ke beech
            # wala hyphen yahin "minus" karo; shuru wala
            # minus (arr[-1], slice step -1) aur quote wali
            # key nahi phanste. Slice ke har hisse par bhi
            # yahi (a[1-n:2-m], a[1:10-2]).
            if "'" not in inner and '"' not in inner:
                inner = re.sub(
                    r"(?<=[\w\)])\s*-\s*(?=[\w\(])",
                    " minus ", inner)
            # Quote wali key: d['a-b'] mein "a minus b prime"
            # banta tha (band quote derivative samjha gaya) aur
            # config['max-size'] mein hyphen vaise ka vaisa
            # bachta tha. Quote hata kar key ka hyphen
            # "hyphen" bolo; slice-colon wala hissa bhi
            # quote key par nahi chalega (d['a:b']).
            # Key ke andar ka colon bhi yahin "colon" bolo:
            # d['a:b'] "a anupaat b" (ratio niyam), config
            # ['db:host'] aur d['10:30'] mein colon vaise ka
            # vaisa bachta tha. Dict key {'db:host': ...}
            # pehle se "db colon host" bolta hai, wahi roop.
            _qm = re.fullmatch(r"(['\"])(.+)\1", inner)
            if _qm:
                inner = re.sub(r"(?<=\w)-(?=\w)",
                               " hyphen ", _qm.group(2))
                inner = re.sub(r"\s*:\s*", " colon ",
                               inner).strip()
            elif ":" in inner and "?" not in inner:
                parts = [part.strip() for part in inner.split(":")]
                if len(parts) == 2:
                    inner = (parts[0] or "shuru") + " se " + \
                        (parts[1] or "aakhir tak")
                elif len(parts) == 3:
                    # a[::] / a[1::] mein khaali step ke baad
                    # akela "step" bachta tha; step ho tabhi bolo.
                    inner = (parts[0] or "shuru") + " se " + \
                        (parts[1] or "aakhir tak") + \
                        (" step " + parts[2] if parts[2] else "")
            spoken.append("index " + inner)
        return " ".join(spoken)
    # Bracket ke andar space wala slice b[ :3] / b[ ::-1] /
    # b[ 1:3 ] nahi pakda jata tha (pehla akshar space hone
    # par niyam ruk jata tha) aur colon vaise ka vaisa
    # bachta tha. Andar ke shuru ka space chalo, lekin
    # khaali int[]/int[ ] aur space wala list [1, 2] (naam
    # se chipka nahi) ab bhi nahi phanste.
    _idx = r"(?:\[\s*(?:[^\[\]\s:][^\[\]]{0,39}|:[^\[\]]{0,39})\]){1,4}"
    text = re.sub(r"\b([A-Za-z_]\w*)(" + _idx + r")",
                  _index_words, text)
    text = re.sub(r"(\))(" + _idx + r")",
                  _index_words, text)
    # UUID aur MAC address bilkul bigad jate the: UUID ka
    # 550e8400 scientific notation ban kar "550 guna 10 power
    # 8400" aur MAC ka 1A "1 ampere" banta tha. Dono ko sabse
    # pehle akshar-ank alag-alag, dash/colon shabdon mein bolo;
    # comma isliye taaki baad wala ikai-niyam akshar na pakde.
    # Samay 10:30 aur ratio 3:2 MAC nahi hain (6 hex jode
    # chahiye), aam hyphen wala shabd UUID nahi hai.
    def _spell_groups(value, sep_word):
        parts = re.split(r"[-:]", value)
        return (", " + sep_word + ", ").join(
            ", ".join(part.upper()) for part in parts)
    text = re.sub(
        r"(?:\bUUID\s+)?\b([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-"
        r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})\b",
        lambda m: "UUID " + _spell_groups(m.group(1), "dash"),
        text, flags=re.I)
    text = re.sub(
        r"(?:\bMAC(?:\s+address)?\s+)?"
        r"(?<![0-9A-Fa-f:])"
        r"((?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}"
        r"|(?:[0-9A-Fa-f]{2}:){7}[0-9A-Fa-f]{2})"
        r"(?![0-9A-Fa-f:])",
        lambda m: "MAC address " + _spell_groups(m.group(1), "colon"),
        text, flags=re.I)
    # Hyphen wala Windows roop 00-1A-2B-3C-4D-5E bhi MAC
    # hai, pehle "00 se 1 ampere minus 2 B minus..." banta
    # tha. Is roop mein kam se kam ek A-F akshar maango
    # taaki taareekh/phone jaise sirf-ank wale hyphen
    # samooh MAC na banein.
    text = re.sub(
        r"(?:\bMAC(?:\s+address)?\s+)?"
        r"(?<![0-9A-Fa-f-])"
        r"(?=[0-9A-Fa-f-]*[A-Fa-f])"
        r"((?:[0-9A-Fa-f]{2}-){5}[0-9A-Fa-f]{2}"
        r"|(?:[0-9A-Fa-f]{2}-){7}[0-9A-Fa-f]{2})"
        r"(?![0-9A-Fa-f-])",
        lambda m: "MAC address " + _spell_groups(m.group(1), "dash"),
        text, flags=re.I)
    # Hex color code bigad jata tha: #D32F2F "hash D32F2 farad"
    # (aakhri F ikai ban gaya), #12345678 ka hash gayab aur
    # #fff vaise ka vaisa. 6/8 ank wala #code rang hi hota hai;
    # 3/4 wala tabhi pakdo jab usmein a-f akshar ho, taaki
    # issue #123 / room #5 na phanse. #include, #header,
    # #coding aur C# hex-roop nahi hain, ve nahi phanste.
    text = re.sub(
        r"(?<!\w)#(?=[0-9A-Fa-f]*[A-Fa-f])"
        r"([0-9A-Fa-f]{3,4})(?![0-9A-Za-z])",
        lambda m: "hash " + ", ".join(m.group(1).upper()), text)
    text = re.sub(
        r"(?<!\w)#([0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?)"
        r"(?![0-9A-Za-z])",
        lambda m: "hash " + ", ".join(m.group(1).upper()), text)
    # File path galat bolta tha: C:\Users\Ankit mein colon bachta
    # aur backslash gayab, /etc/passwd "by etc by passwd",
    # src/main.py "src by main", ./run.sh ". by run" aur
    # ~/Documents mein ~ gayab ho jata tha. Sirf asal path-roop
    # badlo: drive/UNC/backslash-wala, slash se shuru hone wala
    # do-hisse wala, extension par khatm hone wala relative path
    # aur ./ ../ ~/ wala. a/b bhaag, input/output, and/or, km/h,
    # taareekh aur https:// nahi phanste. Regex escape \d / \n
    # ka backslash bhi gayab tha, wo bhi bolo.
    def _path_words(match):
        return match.group(0).replace("/", " slash ").replace(
            ".", " dot ")
    # Escape sequence aadha gayab/chipka banta tha: "Hello\nworld"
    # "backslash nworld", "Name:\tAnkit" sirf "t Ankit" (backslash
    # gayab), akela \r/\a/\f/\v/\0 sirf akshar, \u0041 "u0041",
    # \" ka backslash gayab aur "a\\nb" mein "adouble backslash nb"
    # chipkaav. Quote ke andar wala \n/\t/\r aadi escape hi hota
    # hai, isliye wahan akshar alag bolo; lekin quote mein drive
    # path "C:\notes" ho to use path hi rehne do. Quote ke bahar
    # sirf pakke roop pakdo: akela escape akshar, bade akshar/
    # ank/quote se pehle wala, aur a\nb jaisa ek-akshar wala, taaki
    # C:\notes\test, \alpha/\frac aur \\server share na phansein.
    text = re.sub(r'\\"', " backslash quote ", text)
    text = re.sub(r"(?<=\w)\\\\([ntr])([a-z])(?![a-z])",
                  r" double backslash \1 \2", text)
    def _quoted_escape(match):
        inner = match.group(1)
        if re.search(r"[A-Za-z]:\\", inner):
            return match.group(0)
        inner = re.sub(r"\\\\([ntr])(?=[a-z])",
                       r" double backslash \1 ", inner)
        inner = re.sub(r"\\([ntrbfav0])", r" backslash \1 ", inner)
        return '"' + inner + '"'
    text = re.sub(r'"([^"\n]*)"', _quoted_escape, text)
    text = re.sub(r"(?<![\w\\])\\u([0-9A-Fa-f]{4})(?![0-9A-Fa-f])",
                  r"backslash u \1", text)
    text = re.sub(r"(?<![\w\\])\\x([0-9A-Fa-f]{2})(?![0-9A-Fa-f])",
                  r"backslash x \1", text)
    text = re.sub(r"(?<![\w\\])\\([ntrbfav0])(?=[A-Z0-9\"')\]}])",
                  r"backslash \1 ", text)
    text = re.sub(r"(?<=\w)\\([ntr])([a-z])(?![a-z])",
                  r" backslash \1 \2", text)
    text = re.sub(r"(?<=[\w):])\\\\(?=[\w])",
                  " double backslash ", text)
    text = re.sub(r"\\\\(?=[A-Za-z])", "double backslash ", text)
    text = re.sub(r"\b([A-Za-z]):\\", r"\1 drive backslash ", text)
    text = re.sub(r"(?<=[\w)])\\(?=[\w(])", " backslash ", text)
    text = re.sub(r"(\bbackslash [\w-]+)\.(csv|log|sh)\b",
                  r"\1 dot \2", text)
    text = re.sub(r"(?<!\w)\\([dwsbntrfav0])\b", r"backslash \1", text)
    text = re.sub(r"(?<![\w/.])/(?:[\w.-]+/)+[\w-]*(?:\.[\w-]+)*",
                  _path_words, text)
    text = re.sub(r"(?<![\w/.])(?:\.\.?|~)/(?:[\w-]+/)*"
                  r"[\w-]*(?:\.[\w-]+)*",
                  lambda m: m.group(0).replace(
                      "~/", "home slash ").replace(
                      "../", "dot dot slash ").replace(
                      "./", "dot slash ").replace(
                      "/", " slash ").replace(".", " dot "), text)
    text = re.sub(r"(?<![\w/.])[\w.-]+(?:/[\w.-]+)+"
                  r"\.(?:py|js|ts|java|c|cpp|h|html|css|json|txt|"
                  r"md|csv|log|sh|pdf|xml|yml|yaml|sql|db)\b",
                  _path_words, text)
    # Code comment ka niyam hi nahi tha: "// comment hai" professor
    # "by by comment hai" aur "/* block */" "by block by" bolta
    # tha. Block comment kahin bhi ho, marker hata kar "comment"
    # bolo; line comment sirf line ki shuruaat ya ; { } ke baad
    # wala pakdo taaki a//b / a // b floor division aur https://
    # wala roop na phanse.
    # Label pehle se likha ho ("comment /* hello */",
    # "block comment /* hello */") ya comment ke andar hi
    # "comment" se shuruaat ho ("/* comment */") to
    # "comment comment" dohra banta tha; tab ek hi bolo.
    def _block_comment_repl(match):
        label, body = match.group(1), match.group(2)
        if re.match(r"comment\b", body, flags=re.I):
            return " " + body + " "
        if label:
            return label + body + " "
        return " comment " + body + " "
    text = re.sub(r"(\bcomment\s*:?\s*)?/\*+\s*(.*?)\s*\*+/",
                  _block_comment_repl, text, flags=re.S | re.I)
    text = re.sub(r"(^|[;{}]\s*)//\s*(?=comment\b)", r"\1", text,
                  flags=re.M | re.I)
    text = re.sub(r"(^|[;{}]\s*)//\s*", r"\1comment ", text,
                  flags=re.M)
    # Logical assignment ka niyam hi nahi tha: a ||= b "a ya bitwise
    # or barabar b", a &&= b "a and bitwise and barabar b" aur
    # a ??= b "a ?? barabar b" banta tha, kyunki neeche wale |= / &=
    # pehle pakde jate the. Ye compound assignment se pehle badlo.
    # Spread/rest ...arr vaise ka vaisa bachta tha (professor bolta
    # hi nahi tha); sirf shabd se chipka ... badlo taaki vaakya ka
    # "socho... phir" wala ellipsis na phanse. Python walrus x := 5
    # "x : barabar 5" banta tha.
    text = text.replace("||=", " logical or barabar ")
    text = text.replace("&&=", " logical and barabar ")
    text = text.replace("??=", " nullish barabar ")
    # JS template literal ka ${name} "dollars name" bolta tha
    # (`Hello ${name}`, ${user.name}, ${a + b}); shell wala
    # ${...} upar _shell_line mein pehle hi badal chuka hai,
    # isliye bacha hua ${...} template/prose hai — $ aur
    # brace hata kar andar wala expression hi bolo.
    text = re.sub(r"\$\{([^{}]+)\}", r"\1", text)
    # "spread ...args" / "spread operator ...args" mein
    # spread do baar bolta tha; shabd pehle se ho to chinh
    # wala dohraav hatao, akela ...args spread hi rahe.
    text = re.sub(r"\b(spread(?:\s+operator)?)\s+\.\.\."
                  r"(?=[A-Za-z_])", r"\1 ", text, flags=re.I)
    text = re.sub(r"(?<![\w.])\.\.\.(?=[A-Za-z_])", "spread ", text)
    text = re.sub(r"\s*:=\s*", " walrus assignment ", text)
    # Q/A label-colon galat bolta tha: "Q: CPU kya hai? A: central"
    # aur "Sawal: ...? Jawab: ..." mein sawal wala ? ternary ban
    # kar "ho to A varna" bolta tha, kyunki segment mein label ka
    # colon tha aur A/Jawab prose label list mein nahi the. Ques:/
    # Ans:/Ans1:/A1./A2. vaise ke vaise ya chipke (answer1:) bachte
    # the. Label vaakya-shuruaat ya . ! ? ke baad ho tabhi badlo,
    # ternary se pehle, taaki colon hi na bache. MCQ options
    # (A: RAM B: ROM) mein A: Answer nahi hai — B:/C:/D: dikhe to
    # A: chhodo; A. sirf ? ke baad (A. Sharma initial na phanse),
    # A: drive aur Q. No. 5 / Q.1 wale purane roop bhi na phanse.
    # Colon label se chipka ho tabhi badlo — ternary wala
    # "cond ? Answer : Other" (colon se pehle space) na phanse.
    _label_prefix = r"(^|(?<=[.!?\n])\s*)"
    text = re.sub(
        _label_prefix + r"(Question|Answer|Sawal|Jawab|Prashna?|Uttar)"
        r":\s*",
        lambda m: m.group(1) + m.group(2) + ", ", text,
        flags=re.I | re.M)
    text = re.sub(
        _label_prefix + r"(?:ques|quest)\.?\s*(\d*)\s*[:.]\s*"
        r"(?=[A-Za-z])",
        lambda m: m.group(1) + "Question"
        + (" " + m.group(2) if m.group(2) else "") + ", ",
        text, flags=re.I | re.M)
    text = re.sub(
        _label_prefix + r"ans\.?\s*(\d*)\s*[:.]\s*(?=[\w])",
        lambda m: m.group(1) + "Answer"
        + (" " + m.group(2) if m.group(2) else "") + ", ",
        text, flags=re.I | re.M)
    text = re.sub(
        _label_prefix + r"Q\s*(\d+):\s*(?=[A-Za-z])",
        lambda m: m.group(1) + "Question " + m.group(2) + ", ",
        text, flags=re.M)
    text = re.sub(
        _label_prefix + r"Q\s*[:.]\s*(?=[A-Za-z])(?!No\.?\s*\d)",
        lambda m: m.group(1) + "Question, ", text, flags=re.M)
    text = re.sub(
        _label_prefix + r"A\s*(\d+)\s*[:.]\s*"
        r"(?=[A-Za-z]{2,}|\d+\s+[A-Za-z])",
        lambda m: m.group(1) + "Answer " + m.group(2) + ", ",
        text, flags=re.M)
    if not re.search(r"(?:^|[\s.!?])[BCD]\s*[:.)]\s", text,
                     flags=re.M):
        text = re.sub(
            _label_prefix + r"A:\s*(?![Dd]rive\b)"
            r"(?=[A-Za-z]{2,}|\d+\s+[A-Za-z])",
            lambda m: m.group(1) + "Answer, ", text, flags=re.M)
        text = re.sub(r"(\?\s*)A\s*\.\s*(?=[A-Z][a-z]|[a-z]{2,})",
                      r"\1Answer, ", text)
    # Elvis operator a ?: b vaise ka vaisa bachta tha (x = a ?: b,
    # name ?: 'Guest', a?:b sab); matlab hai a ho to a, varna b.
    # Shell ${name:?error} ulta roop hai aur upar pehle hi badal
    # chuka hai, ?. (optional chain) aur ?? (nullish) isse alag
    # hain. Operand ke turant baad wala ?: hi badlo.
    text = re.sub(
        r"(?<=[\w\)\]\'\"])\s*\?\s*:\s*(?=[\w\"'\(\[])",
        ", na ho to ", text)
    # Ternary operator ka niyam hi nahi tha: a > b ? a : b mein
    # "?" aur ":" vaise ke vaise bachte the (professor bolta hi
    # nahi tha). Condition ke baad ? ... : ... wala roop hi
    # badlo; ?. (optional chain), ?? (nullish) aur vaakya wala
    # sawal "kya hua? batao" nahi phansta kyunki wahan aage
    # colon wala hissa nahi hota. Nested ternary ke liye do baar.
    # Lekin prose sawal ke baad label-colon bhi phans jata tha:
    # "What is CPU? Answer: ..." aur "Kya samajh aaya? Note: ..."
    # "ho to Answer varna" bante the. Isliye ? se pehle wala
    # hissa dekho: code nishan (= < > bracket aadi) ya code
    # keyword ho to ternary pakka; bina nishan ke kai saada
    # shabd hon, ya beech mein Answer/Note/Example jaisa bada
    # label ho, to ye prose sawal hai — vaise hi chhodo.
    _prose_labels = {
        "answer", "note", "example", "start", "yes", "no",
        "haan", "really", "hint", "solution", "explanation",
        "matlab", "dhyaan", "important", "definition",
        "jawab", "uttar", "ans",
    }

    def _ternary_repl(match, _src=None):
        middle = match.group(1).strip()
        before = (_src or "")[:match.start()]
        segment = re.split(r"[.;\n{}]", before)[-1].strip()
        code_mark = bool(re.search(r"[=<>\!&|()\[\]+*/%0-9]", segment))
        code_word = bool(re.match(
            r"(?:return|print|if|while|for|let|const|var|echo|"
            r"case|throw|yield)\b", segment))
        plain_words = re.findall(r"[A-Za-z]+", segment)
        prose = False
        if not code_mark and not code_word:
            if len(plain_words) >= 2 and segment.replace(
                    " ", "").isalpha():
                prose = True
            elif (middle[:1].isupper()
                    and middle.lower() in _prose_labels):
                prose = True
        if prose:
            return match.group(0)
        return " ho to " + match.group(1) + " varna "

    for _ in range(2):
        _src = text
        text = re.sub(
            r"(?<=[\w\)\]])\s*\?(?![.?=])\s*"
            r"([\w\"'\(\[][\w\s.()\[\]'\"+\-*/%<>=!&|]{0,40}?)\s*"
            r":(?![=:])\s*(?=[\w\"'\(\[])",
            lambda m, s=_src: _ternary_repl(m, s), text)
    # Board ke chinh bolne layak shabdon mein: teer, barabar, plus
    # aur aam sankshipt shabd professor akshar-akshar na bole.
    # Spaceship <=> "chhota hai isliye" aur regex match =~ sirf
    # "barabar" / !~ mein "!" vaise ka vaisa banta tha; ye teeno
    # ->/=>/<=/!= se pehle pakdo warna chinh toot jayega.
    text = text.replace("<=>", " spaceship comparison ")
    # ~= lagbhag-barabar hai (pi ~= 3.14); pehle ~ gayab hokar
    # sirf "barabar" banta tha, matlab badal jata tha. =~ regex
    # match alag hai, wo vaise hi rahe.
    text = text.replace("~=", " lagbhag barabar ")
    text = text.replace("=~", " regex match ").replace("!~", " regex match nahi ")
    # Pipe |> "ya bada hai", dono-taraf teer <-> "chhota hai se"
    # aur lambe teer -->/<-- mein ek "-" bachta tha; ye ->/=> aur
    # chhota/bada wale niyamon se pehle pakdo. => vaise hi rakho:
    # tark mein iska matlab "isliye" hi hai.
    text = text.replace("|>", " pipe operator ")
    # Ulta teer disha ulta bolta tha: A ← B aur A ⟵ B dono
    # "A se B" bante the, matlab B se A ki jagah A se B samajh
    # aata tha. Vaakya ke shuru/bracket ke baad wala akela-token
    # roop ulta karke "B se A" bolo; x <- 5 assignment hai,
    # isliye ank wale RHS par "x mein 5". Multiword operand par
    # swap nahi karte (garam paani ← thanda paani bigad jata),
    # wahan neeche wala "ulta disha mein" fallback disha
    # saaf rakhta hai. ASCII <- sirf dono taraf space wala
    # pakdo, taaki a<-5 / a < -5 comparison na phanse.
    text = re.sub(
        r"(^|[.,;:!?(\[]\s*)([A-Za-z_]\w*)\s+<-\s+(\d+(?:\.\d+)?)"
        r"(?=\s*(?:[.,;:!?)\]]|$))",
        r"\1\2 mein \3", text)
    text = re.sub(
        r"(^|[.,;:!?(\[]\s*)(\w+)\s*(?:←|⟵)\s*(\w+)"
        r"(?=\s*(?:[.,;:!?)\]]|$|"
        r"\b(?:hai|hota|hoti|milta|milti|aata|aati|jaata|jaati|"
        r"banta|banti|rahta|rahti)\b))",
        r"\1\3 se \2", text)
    text = re.sub(
        r"(^|[.,;:!?(\[]\s*)(\w+)\s+<-{1,3}\s+(\w+)"
        r"(?=\s*(?:[.,;:!?)\]]|$|"
        r"\b(?:hai|hota|hoti|milta|milti|aata|aati|jaata|jaati|"
        r"banta|banti|rahta|rahti)\b))",
        r"\1\3 se \2", text)
    text = text.replace("<->", " dono taraf ").replace("<-->", " dono taraf ")
    text = text.replace("<--->", " dono taraf ")
    text = text.replace("--->", " se ").replace("-->", " se ")
    text = text.replace("<---", " ulta disha mein ")
    text = text.replace("<--", " ulta disha mein ")
    text = text.replace(" <- ", " ulta disha mein ")
    # C/C++ pointer chinh galat bolte the: ptr->data "ptr se data",
    # int *p "int guna p", *p ka star gayab, p = &x "and x" banta
    # tha. Bina-space wala identifier->identifier arrow operator
    # hai (spaced Delhi -> Mumbai aur x->0 / n->infinity limit
    # wala roop "se" hi rahe); type ke baad *p pointer ghoshna,
    # = ( , ; ke baad *p deref "star p" aur &x "address of x" hai.
    # Guna a * b / a *b, markdown *shabd* aur Ram & Shyam wala
    # and nahi phansta kyunki wahan ye code-roop nahi hota.
    for _ in range(3):
        text = re.sub(r"\b([A-Za-z_]\w*)->(?!(?:infinity|inf)\b)"
                      r"([A-Za-z_]\w*)", r"\1 arrow \2", text)
    text = re.sub(r"\b(int|char|float|double|void|long|short|"
                  r"unsigned|bool|byte)\s*\*\s*([A-Za-z_]\w*)",
                  r"\1 pointer \2", text)
    text = re.sub(r"(^|[=(:,;]\s*|\breturn\s+)\*([A-Za-z_]\w*)(?![\w*])",
                  r"\1star \2", text)
    text = re.sub(r"([=(:,;]\s*|\breturn\s+)&([A-Za-z_]\w*)",
                  r"\1address of \2", text)
    # Python function signature ke chinh galat bolte the:
    # def f() -> int: mein "se int" aur **kwargs ka double-star
    # bilkul gayab (bold wala niyam kha jata tha), jabki *args
    # "star args" sahi tha. Return annotation sirf tab pakdo
    # jab ) ke baad -> type aur phir : aaye, taaki Delhi ->
    # Mumbai aur f(x) -> y mapping "se" hi rahe. **kwargs sirf
    # ( ya , ke baad wala pakdo aur band ** wala bold roop
    # (**important**) na phanse; 2 ** 10 power vaise hi rahe.
    # Union return `-> dict | None:` aur ellipsis wala
    # `-> tuple[int, ...]:` is charset se bahar tha, isliye
    # "se dict ya None:" bolta tha. | aur . bhi chalega;
    # colon ki shart vaise hi hai, mapping nahi phansta.
    text = re.sub(r"\)\s*->\s*([A-Za-z_][\w\[\], |.'\"]*?)"
                  r"\s*:(?=\s|$)",
                  r") returns \1:", text)
    text = re.sub(r"([(,\[]\s*)\*\*([A-Za-z_]\w*)(?!\w*\*\*)",
                  r"\1double star \2", text)
    # Limit wala teer "se" galat hai: x->0 / n->infinity /
    # x→∞ / t→5 mein ek-akshar variable ank ya infinity ki
    # taraf badhta hai, isliye "tends to" bolo (lim wala roop
    # upar pehle hi aisa banta hai). Delhi -> Mumbai aur
    # A -> B reaction mein target shabd/akshar hai, wo "se"
    # hi rahe; ptr->data pointer upar pakda ja chuka hai.
    # Bache roop bhi "se" bolte the: x→a / x→c / u→v (chhota
    # akshar se chhota akshar), f(x)→L / f(x)→5, a_n→L /
    # s_n→S, Δx→0 / θ→0, x→π, x→-a aur ek-tarfa x→0+ /
    # x→a- / x→0^+ (0 plus bolta tha, plus side nahi).
    # Ulta 20°C → 30°C mein C ko variable samajh kar
    # "Celsius tends to 30" bolta tha — degree chinh ke
    # baad wala akshar variable nahi hai. Sirf pakke ganit
    # roop: chhota-akshar/function/sequence/Greek baayein,
    # daayein ank/infinity/chhota akshar/L/S/pi; bade akshar
    # sirf ank/infinity par (T→300), A→B/P→Q "se" hi rahe.
    # f: x → y mapping (colon ke turant baad) nahi phansta.
    def _limit_arrow_repl(match):
        target = match.group(2)
        side = match.group(3) or ""
        target = (target.replace("-", "minus ", 1)
                  .replace("+", "plus ", 1)
                  .replace("∞", "infinity").replace("π", "pi"))
        if side.endswith("+"):
            target += " plus side"
        elif side.endswith("-"):
            target += " minus side"
        return match.group(1) + " tends to " + target
    _limit_rhs = (r"([-+]?\s*(?:∞|infinity)|∞|infinity|"
                  r"[-+]?\d+(?:\.\d+)?|-?[a-z]|L|S|π)")
    text = re.sub(
        r"(?<![\w°])(?<!:\s)([A-Za-z]\s*\([^()]{1,30}\)|"
        r"[A-Za-z]_[A-Za-z0-9]+|Δ[A-Za-z]|"
        r"[θεδαβγλμφ]|[a-z])\s*(?:->|→)\s*"
        + _limit_rhs + r"(\^?[+-])?(?![\w])",
        _limit_arrow_repl, text)
    text = re.sub(r"(?<![\w°])([A-Z])\s*(?:->|→)\s*"
                  r"([-+]\s*(?:∞|infinity)|∞|infinity|"
                  r"[-+]?\d+(?:\.\d+)?)(\^?[+-])?(?![\w])",
                  _limit_arrow_repl, text)
    text = text.replace("->", " se ").replace("=>", " isliye ")
    # Akela -∞ "- infinity" bolta tha (x < -∞ mein bhi).
    # Limit-teer niyam ke baad rakho taaki x→-∞ ka "tends
    # to minus infinity" na toote; interval wala roop upar
    # pehle hi shabdon mein ban chuka hai.
    text = re.sub(r"-\s*∞", "minus infinity", text)
    # Compound assignment sabse pehle: b -= 3 "- barabar", c *= 2
    # sirf "barabar" (* gayab) aur d /= 4 "by barabar" banta tha.
    # Lambe roop (**=, //=, <<=, >>=) chhote se pehle, warna
    # >>= ka ">=" pehle pakda jayega.
    for op, word in (("**=", "power barabar"), ("//=", "floor division barabar"),
                     ("<<=", "left shift barabar"),
                     (">>=", "right shift barabar"),
                     ("+=", "plus barabar"), ("-=", "minus barabar"),
                     ("*=", "guna barabar"), ("/=", "bhaag barabar"),
                     ("%=", "modulo barabar"),
                     ("&=", "bitwise and barabar"),
                     ("|=", "bitwise or barabar"),
                     ("^=", "bitwise xor barabar")):
        text = text.replace(op, " " + word + " ")
    # ">=" aur "<=" akela "=" badalne se pehle, warna chinh toot jayega.
    text = text.replace(">=", " bada ya barabar ").replace("<=", " chhota ya barabar ")
    # Code/ganit ke chinh bhi akela "=" / "+" badalne se pehle, warna
    # "!=" galat " ! barabar" aur "==" "barabar barabar" ban jata tha.
    # !== aur != ek jaise bolte the, jabki ===/== alag hain;
    # strict wala bhi alag bolo.
    text = text.replace("!==", " triple barabar nahi ").replace("!=", " barabar nahi hai ")
    # Generics ka niyam hi nahi tha: List<String> "List chhota hai
    # String bada hai", Map<String, Integer> aur vector<int> bhi
    # vaise hi, aur diamond new ArrayList<>() "barabar nahi hai"
    # banta tha. Sirf bina-space chipka <Type> wala roop badlo
    # (Capitalized class ya jaana-maana container), nested ke liye
    # andar se bahar teen baar; aam tulna a < b / a<b>c nahi phansta.
    _generic_left = (r"([A-Z][A-Za-z0-9_]+|vector|list|map|set|queue|"
                     r"stack|deque|pair|optional|unordered_map|"
                     r"unordered_set|priority_queue|array|tuple|"
                     r"shared_ptr|unique_ptr|weak_ptr|atomic|future|"
                     r"function|span|dictionary|hashmap|hashset)")
    text = re.sub(r"\b" + _generic_left + r"<>", r"\1", text)
    for _ in range(3):
        text = re.sub(
            r"\b" + _generic_left +
            r"<\s*(\??\s*[A-Za-z_][\w\s,\[\]*&]*?)\s*>",
            _generic_repl, text)
    # SQL ka <> bhi barabar-nahi hai; bina niyam ke woh
    # "chhota hai bada hai" banta tha. |x| / |-5| / |a-b| mod
    # hai, "ya x ya" nahi; bina-space wala roop hi pakdo taaki
    # bitwise a | b aur table wali | Name | line na phanse.
    text = text.replace("<>", " barabar nahi hai ")
    text = re.sub(r"\|(-?[\w.]+(?:[-+*/][\w.]+)*)\|", r" mod \1 ", text)
    # Space wala mod bhi "ya ... ya" banta tha: |a - b|,
    # | x + 2 |, | -5 | mein khada chinh "ya" bolta tha.
    # Sirf ganit-roop pakdo: andar chhote operand (akshar,
    # ank, f(x)) ke beech + - * / ^ ho, ya akela negative
    # ank ho. Table wali | Name | Age | / | 5 | 10 | line,
    # bitwise a | b, pipe ls | grep aur set-builder wala
    # chinh nahi phansta kyunki unmein ye roop nahi hota.
    _mod_operand = (r"(?:\(?[A-Za-z0-9]{1,3}(?:\([^()]{1,20}\))?\)?|"
                    r"\d+(?:\.\d+)?[A-Za-z]?)")
    text = re.sub(
        r"(?<![\w\)\]\|])\|\s*(-?" + _mod_operand +
        r"(?:\s*[-+*/^]\s*-?" + _mod_operand + r")+)\s*\|"
        r"(?![\w\|])",
        r" mod \1 ", text)
    text = re.sub(r"(?<![\w\)\]\|])\|\s*(-\d+(?:\.\d+)?)\s*\|"
                  r"(?![\w\|])", r" mod \1 ", text)
    text = text.replace("===", " triple equal ").replace("==", " double equal ")
    text = text.replace("&&", " and ").replace("||", " or ")
    # Markdown bold (**shabd**) power wale ** se pehle hatao,
    # warna band wala ** "power" ban jata hai. Lekin operand se
    # chipka ** bold nahi, power hai: a**3 + b**3 mein beech
    # wala **3 + b** bold samajh kar kha jata tha aur dono cube
    # gayab ho jate the ("a 3 plus b 3"). Isliye khulne wala **
    # operand (akshar/ank/bracket) ke turant baad ho to bold
    # mat mano; **important** / (**note**) vaise hi rahenge.
    text = re.sub(r"(?<![\w\)\]])\*\*([^\s*][^*]*[^\s*]|[^\s*])\*\*",
                  r"\1", text)
    # Baaki code operatoron ka niyam hi nahi tha: x**2 sirf "x 2",
    # a//b "a by by b", x << 2 "chhota hai chhota hai" aur prefix
    # ++i "plus plus i" / --i vaise ka vaisa banta tha (postfix
    # i++ pehle se "i increment" tha). ** markdown bold se pehle
    # pakdo, lekin sirf operand ke turant baad wala (space wala
    # sirf ank-ank ke beech) taaki **shabd** bold hi rahe; //
    # mein https:// wala nahi phansta kyunki beech mein : hai.
    # C++ stream operator shift nahi hai: cout << x "cout left
    # shift x" aur cin >> age "cin right shift age" banta tha,
    # jabki ye insertion/extraction operator hain. Sirf woh
    # chain pakdo jo cout/cerr/clog/cin se shuru ho (std:: ke
    # saath bhi); chain ke har << / >> ko badlo aur endl ko
    # "end line" bolo. a << 2 / x >> 1 bit-shift, a <<= 2 aur
    # prose wala "cout << operator" nahi phansta.
    def _stream_words(m):
        seg = m.group(0)
        if m.group(1) == "cin":
            seg = seg.replace(">>", " extraction operator ")
        else:
            seg = seg.replace("<<", " insertion operator ")
            seg = re.sub(r"\bendl\b", "end line", seg)
        return seg
    _stream_operand = (r"(?:\"[^\"]*\"|'[^']*'|\([^()]*\)|"
                       r"[-!]?\w[\w.\[\]]*"
                       r"(?:\s*[+\-*/%]\s*"
                       r"(?:\([^()]*\)|[-!]?\w[\w.\[\]]*))*)")
    text = re.sub(r"(?:^|(?<=\s))(?:std::)?(cout|cerr|clog|cin)"
                  r"(?:\s*(?:<<|>>)\s*(?!operator\b)"
                  + _stream_operand + r")+",
                  _stream_words, text)
    text = text.replace(">>>", " unsigned right shift ")
    text = text.replace("<<", " left shift ").replace(">>", " right shift ")
    # Negative exponent bhi power hai: 2**-1 / x**-2 / e**-x
    # mein ** gayab hokar sirf "2 -1" bachta tha; aage wala
    # "power -" niyam use "power minus" bol deta hai.
    text = re.sub(r"([\w\)\]])\*\*\s*(?=[\w\(\-])", r"\1 power ", text)
    # Space wala ** bhi power hai jab dono taraf operand ho:
    # x ** y, x ** 2, 2 ** n mein power gayab ho jata tha (purana
    # niyam sirf ank-ank pakadta tha). Bold **shabd** nahi
    # phansta kyunki usmein ** ke baad space nahi hota aur bold
    # upar pehle hi hat chuka hai.
    text = re.sub(r"([\w\)\]])\s+\*\*\s+(?=[\w\(\-])", r"\1 power ", text)
    text = re.sub(r"([\w\)\]])\s*//\s*(?=[\w\(])", r"\1 floor division ", text)
    # CLI flag pre-decrement se pehle: git --version "pre decrement
    # version" banta tha. Flag command ke baad space ke saath aata
    # hai aur chhote aksharon ka lamba naam hota hai; x = --count
    # ya (--count mein pehle operator hai, isliye woh nahi phansta,
    # aur --x ek-akshar wala pre decrement hi rehta hai.
    text = re.sub(r"(?<=[A-Za-z0-9_.\-/])\s+--([a-z][a-z0-9]+(?:-[a-z0-9]+)*)",
                  lambda m: " double dash "
                  + m.group(1).replace("-", " dash "), text)
    # Ek-dash CLI flag "minus" banta tha: git commit -m "git commit
    # minus m", ls -la "minus la", rm -rf, tar -xzf. Flag sirf
    # jaane-pehchane command ke baad wale hisse mein badlo, taaki
    # ganit ka a -b / score -5 / well-known na phanse. Hindi
    # kriya aate hi hissa khatm (command ke baad ki vyakhya mein
    # minus wala ganit aa sakta hai). Chipke chhote flag akshar-
    # akshar bolo (-la = dash l a), shabd wale flag vaise hi
    # (-jar, -std); -O2 jaisa ank wala chipka rahe.
    _cli_cmds = (r"git|ls|rm|cp|mv|mkdir|rmdir|touch|pwd|cat|grep|"
                 r"chmod|chown|python3?|pip3?|npm|npx|node|yarn|pnpm|"
                 r"gcc|g\+\+|curl|wget|docker|kubectl|ssh|scp|tar|"
                 r"zip|unzip|java|javac|flutter|adb|ffmpeg|mysql|"
                 r"psql|systemctl|ping|ps|kill|echo|apt|brew|cargo|"
                 r"rustc|php|ruby|perl|bash|powershell|cmake|makefile")
    _cli_stop = (r"chalao|karo|likho|dekho|hai|hain|mein|se|par|ko|"
                 r"aur|phir|to|bhi|ye|yeh|wo|woh|iska|uska|matlab|"
                 r"nikalo|batao|samjho|dhyaan|note")
    def _cli_flag_words(match):
        seg = match.group(0)
        def _flag(fm):
            flag = fm.group(1)
            if (len(flag) > 1 and flag.isalpha()
                    and flag.lower() not in (
                        "jar", "std", "all", "help", "version",
                        "verbose", "quiet", "force", "recursive",
                        "global", "local", "save", "dev")):
                flag = " ".join(flag)
            return " dash " + flag + (" barabar " if fm.group(2) else "")
        seg = re.sub(r"(?<=\s)-([A-Za-z][A-Za-z0-9]*)(=?)"
                     r"(?=[\s\w\"']|$)", _flag, seg)
        return seg
    text = re.sub(r"\b(?:" + _cli_cmds + r")\b"
                  r"(?:\s+(?!(?i:" + _cli_stop + r")\b)"
                  r"(?:[^\s.;]|\.(?=[A-Za-z0-9]))+){0,12}",
                  _cli_flag_words, text)
    text = re.sub(r"(^|[\s=(:,;])\+\+([a-zA-Z_]\w*)",
                  r"\1pre increment \2", text)
    text = re.sub(r"(^|[\s=(:,;])--([a-zA-Z_]\w*)",
                  r"\1pre decrement \2", text)
    # Bhashaon ke naam increment se pehle: C++ "C increment" aur
    # C# sirf "C" ban jata tha. .NET bhi "dot NET" bolo.
    # C++17 mein version chipak jata tha ("plus plus17"), isliye
    # peeche space rakho; aam "C++ hai" mein dohra space ant mein
    # saaf ho jata hai.
    text = re.sub(r"\bC\+\+", "C plus plus ", text)
    text = re.sub(r"\b([CF])#", r"\1 sharp", text)
    text = re.sub(r"\.NET\b", "dot NET", text)
    # SQL ka SELECT * aur code ka guna chinh: * chupchaap gayab ho
    # jata tha (2 * 3 sirf "2 3" banta tha). Markdown *shabd* aisa
    # hi rahe, isliye guna sirf do operands ke beech wala * hai.
    text = re.sub(r"\bSELECT\s+\*", "SELECT star", text, flags=re.I)
    # COUNT(*) ka star bhi gayab ho jata tha ("COUNT( )" banta tha).
    text = re.sub(r"\b(COUNT)\s*\(\s*\*\s*\)", r"\1 star", text, flags=re.I)
    # Markdown zor (*shabd*) guna se pehle hatao, warna band
    # wala * agle shabd se guna ban jata hai. Guna wale * ke aas
    # paas space hota hai, isliye woh ismein nahi phansta.
    # (**shabd** upar power wale niyam se pehle hat chuka hai.)
    # Operand se chipka * bhi italic nahi, guna hai: a*b*c
    # "abc" aur 2*3*4 "234" ban jata tha. Khulne wala * operand
    # ke turant baad ho to italic mat mano; *important* vaise
    # hi rahega aur neeche wala guna niyam chipka * bol dega.
    text = re.sub(r"(?<![\w\)\]])\*([^\s*][^*]*[^\s*]|[^\s*])\*",
                  r"\1", text)
    text = re.sub(r"([\w\)\]])\s*\*\s*(?=[\w\(])", r"\1 guna ", text)
    # printf/scanf format specifier galat bolta tha: "%s %c" mein
    # doosra % modulo ban jata tha, "%-10s" "percent -10 second"
    # aur "%.2f" ka dot vaise hi bachta tha. Format wala % shabdon
    # mein kholo; 50% discount (d ke baad akshar), a % b modulo
    # aur 50% marks ismein nahi phanste.
    def _format_repl(match):
        words = []
        for spec in re.findall(r"%([-+0#]*)(\d*)(?:\.(\d+))?"
                               r"(hh|ll|[hlLztj])?([diouxXeEfFgGcsapn%])",
                               match.group(0)):
            flags, width, precision, length, kind = spec
            parts = ["percent"]
            for flag in flags:
                parts.append({"-": "minus", "+": "plus",
                              "0": "zero", "#": "hash"}[flag])
            if width:
                parts.append(width)
            if precision:
                parts += ["dot", precision]
            if length:
                parts += list(length)
            # "%10s" ka "10 s" aage second (ikai) ban jata hai,
            # isliye ank aur s ke beech halka viram rakho.
            if kind == "s" and (width or precision) and not length:
                parts[-1] += ","
            parts.append(kind if kind != "%" else "percent")
            words.append(" ".join(parts))
        return " ".join(words) + " "
    text = re.sub(r"(?<![\w\)\]])(?:%[-+0#]*\d*(?:\.\d+)?"
                  r"(?:hh|ll|[hlLztj])?[diouxXeEfFgGcsapn%]"
                  r"(?![A-Za-z]))+", _format_repl, text)
    # Akshar wala percent "x% of y / r% of P" modulo ban jata
    # tha, jabki "of" ke saath ye hamesha percent hai. Sirf
    # % ke turant baad "of" ho tabhi badlo; a % b modulo hi
    # rahega.
    text = re.sub(r"(\b[A-Za-z]\w*|\))\s*%\s+of\b",
                  r"\1 percent of", text)
    # Modulo wala % percent nahi hai: a % b / 10 % 3 ko "modulo"
    # bolo. Ank ke baad shabd aaye (50% marks) to percent hi rahe.
    text = re.sub(r"(\b[a-zA-Z_]\w*|\)|\])\s*%\s*(?=[a-zA-Z_]\w*|\d)",
                  r"\1 modulo ", text)
    text = re.sub(r"(\d)\s*%\s*(?=\d)", r"\1 modulo ", text)
    # KE = 1/2 m v^2 mein bhinn ke baad wala m mass hai, metre
    # nahi — neeche ikai-niyam "2 m" ko metre bana deta tha.
    # Bhinn ke baad m aur phir akshar-power ho tabhi guna jodo;
    # 1/2 m kapda (aadha metre) aur 1/2 kg nahi phanste.
    text = re.sub(r"(\d\s*/\s*\d)\s+m(?=\s+[a-z]\s*(?:\^|²|³))",
                  r"\1 guna m", text)
    # Dashak/umar wala "90s/1990s" ikai-niyam se "90 second"
    # ban jata tha. Sirf pakke sandarbh badlo: saal wala
    # dashak (1700s-2090s; 100s/1000s gintee wale roop
    # nahi phanste), '90s, early/mid/late/the 90s, 90s ke
    # baad music/gaane/film/fashion/era/zamana/style, aur
    # umar wala "in his 30s / 30s ki umar". Asal seconds
    # (5s, 30s timer, video 90s ka, 90s mein jawab) vaise
    # ke vaise rahenge.
    text = re.sub(r"(?<![\w.])(1[6-9]\d0|20\d0)s(?![A-Za-z])",
                  r"\1 wala dashak", text)
    text = re.sub(r"['’](\d0)s(?![A-Za-z])",
                  r"\1 wala dashak", text)
    text = re.sub(r"\b(early|mid|late|the)([- ])"
                  r"([2-9]0)s(?![A-Za-z])",
                  r"\1\2\3 wala dashak", text,
                  flags=re.IGNORECASE)
    text = re.sub(r"(?<![\w.])([2-9]0)s(?=\s+(?:ke\s+|ki\s+|ka\s+)?"
                  r"(?:music|gaane|gane|film|films|fashion|era|"
                  r"zamana|style)\b)",
                  r"\1 wala dashak", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(his|her|their|my|your)\s+([2-9]0)s"
                  r"(?![A-Za-z])",
                  r"\1 \2 wali umar", text, flags=re.IGNORECASE)
    text = re.sub(r"(?<![\w.])([2-9]0)s\s+ki\s+umar\b",
                  r"\1 wali umar", text, flags=re.IGNORECASE)
    # Frequency/data-rate ikaiyaan camelCase todne se PEHLE poore
    # shabdon mein: warna GHz "G Hz", THz "tesla Hz" aur GBps
    # "G Bps" ban jata tha aur neeche wale ikai-niyam kabhi lagte
    # hi nahi the. Sirf ank ke baad wali ikai badlo.
    for abbr, word in (("GHz", "gigahertz"), ("MHz", "megahertz"),
                       ("kHz", "kilohertz"), ("THz", "terahertz"),
                       ("PHz", "petahertz"),
                       ("GBps", "gigabytes per second"),
                       ("MBps", "megabytes per second"),
                       ("KBps", "kilobytes per second"),
                       ("TBps", "terabytes per second"),
                       ("mAh", "milliampere hour"),
                       ("kWh", "kilowatt hour"),
                       ("MWh", "megawatt hour"),
                       # dBm camelCase se "d Bm" banta tha; baaki
                       # ikaiyon ka koi niyam hi nahi tha, professor
                       # akshar-akshar bolta tha (uF/uA/um ASCII
                       # roop hain, µ wale neeche pehle se hain).
                       ("dBm", "decibel milliwatt"),
                       ("uF", "microfarad"),
                       ("uA", "microampere"),
                       ("um", "micrometre"),
                       ("MV", "megavolt"),
                       ("mL", "millilitre"),
                       ("Nm", "newton metre"),
                       ("mT", "millitesla"),
                       # Dabav wali ikaiyaan bhi camelCase se
                       # "k Pa"/"M Pa"/"millimetre Hg" ban jati
                       # thi, neeche wale niyam kabhi lagte nahi
                       # the. MVA/uV/uH/mmol ka niyam hi nahi tha.
                       ("kPa", "kilopascal"),
                       ("MPa", "megapascal"),
                       ("GPa", "gigapascal"),
                       ("hPa", "hectopascal"),
                       ("mmHg", "millimetre of mercury"),
                       ("MVA", "megavolt ampere"),
                       ("uV", "microvolt"),
                       ("uH", "microhenry"),
                       ("mmol", "millimole"),
                       # MN/us ka niyam hi nahi tha (akshar-akshar
                       # bolta tha); MΩ "M omega" aur mΩ "metre
                       # omega" banta tha, kΩ pehle se theek tha.
                       ("MN", "meganewton"),
                       ("us", "microsecond"),
                       ("MΩ", "megaohm"),
                       ("mΩ", "milliohm"),
                       # GJ/TJ/TW/GVA/uC/nC/pC/uT ka niyam hi nahi
                       # tha; uWb "u Wb", mSv "metre Sv" aur kBq
                       # "k Bq" banta tha.
                       ("GJ", "gigajoule"),
                       ("TJ", "terajoule"),
                       ("TW", "terawatt"),
                       ("GVA", "gigavolt ampere"),
                       ("uC", "microcoulomb"),
                       ("nC", "nanocoulomb"),
                       ("pC", "picocoulomb"),
                       ("uWb", "microweber"),
                       ("uT", "microtesla"),
                       ("mSv", "millisievert"),
                       ("kBq", "kilobecquerel"),
                       # mJ/uJ/nJ/mS/uS/kS/Torr/AU/kat/nT/pT/mC/kC
                       # ka niyam hi nahi tha; mTorr "metre Torr",
                       # uSv "u Sv", MBq "M Bq", mGy "metre Gy" aur
                       # mWb "metre Wb" banta tha.
                       ("mJ", "millijoule"),
                       ("uJ", "microjoule"),
                       ("nJ", "nanojoule"),
                       ("mS", "millisiemens"),
                       ("uS", "microsiemens"),
                       ("kS", "kilosiemens"),
                       ("mTorr", "millitorr"),
                       ("Torr", "torr"),
                       ("AU", "astronomical unit"),
                       ("kat", "katal"),
                       ("Mpc", "megaparsec"),
                       ("kpc", "kiloparsec"),
                       ("Gpc", "gigaparsec"),
                       ("uSv", "microsievert"),
                       ("nSv", "nanosievert"),
                       ("MBq", "megabecquerel"),
                       ("GBq", "gigabecquerel"),
                       ("mGy", "milligray"),
                       ("uGy", "microgray"),
                       ("kGy", "kilogray"),
                       ("mWb", "milliweber"),
                       ("kWb", "kiloweber"),
                       ("nT", "nanotesla"),
                       ("pT", "picotesla"),
                       ("mC", "millicoulomb"),
                       ("kC", "kilocoulomb"),
                       # uW/nW/pW/fs/dBW/nA/pA/nS/aF/kmol/umol/
                       # nmol/pmol/IU/cP/KiB aadi ka niyam hi nahi
                       # tha; GΩ "G omega", TΩ "tesla omega",
                       # dBi "d Bi" aur mEq "metre Eq" banta tha.
                       ("uW", "microwatt"),
                       ("nW", "nanowatt"),
                       ("pW", "picowatt"),
                       ("fs", "femtosecond"),
                       ("dBW", "decibel watt"),
                       ("dBi", "decibel isotropic"),
                       ("S", "siemens"),
                       ("nA", "nanoampere"),
                       ("pA", "picoampere"),
                       ("GΩ", "gigaohm"),
                       ("TΩ", "teraohm"),
                       ("uΩ", "microohm"),
                       ("nS", "nanosiemens"),
                       ("aF", "attofarad"),
                       ("kmol", "kilomole"),
                       ("umol", "micromole"),
                       ("nmol", "nanomole"),
                       ("pmol", "picomole"),
                       ("IU", "international unit"),
                       ("mEq", "milliequivalent"),
                       ("cP", "centipoise"),
                       ("KiB", "kibibyte"),
                       ("MiB", "mebibyte"),
                       ("GiB", "gibibyte"),
                       ("TiB", "tebibyte"),
                       # mN/uN/kA/mF/kF/uL/ug/ng/bps/kbps/kvar/
                       # Mvar/tsp/tbsp/mM/uM/nM/pM/fM ka niyam hi
                       # nahi tha; kDa "k Da", mCi "metre Ci",
                       # cSt "c St", kVAr "kilovolt Ar" aur inHg
                       # "in Hg" banta tha.
                       ("mN", "millinewton"),
                       ("uN", "micronewton"),
                       ("kA", "kiloampere"),
                       ("mF", "millifarad"),
                       ("kF", "kilofarad"),
                       ("uL", "microlitre"),
                       ("ug", "microgram"),
                       ("ng", "nanogram"),
                       ("bps", "bits per second"),
                       ("kbps", "kilobits per second"),
                       ("kvar", "kilovolt ampere reactive"),
                       ("Mvar", "megavolt ampere reactive"),
                       ("kVAr", "kilovolt ampere reactive"),
                       ("inHg", "inches of mercury"),
                       ("mH2O", "metres of water"),
                       ("tsp", "teaspoon"),
                       ("tbsp", "tablespoon"),
                       ("mM", "millimolar"),
                       ("uM", "micromolar"),
                       ("nM", "nanomolar"),
                       ("pM", "picomolar"),
                       ("fM", "femtomolar"),
                       ("kDa", "kilodalton"),
                       ("MDa", "megadalton"),
                       ("mCi", "millicurie"),
                       ("uCi", "microcurie"),
                       ("cSt", "centistoke"),
                       ("mG", "milligauss"),
                       ("uG", "microgauss"),
                       ("kgf", "kilogram force"),
                       ("lbf", "pound force"),
                       # mPa "metre Pa", mHz "metre Hz", uPa/nPa/
                       # uHz "u Pa" aadi bante the; GV/GN/pN/fN/
                       # GS/MS/hL/cL/ML/GL/pg/cg/dg/hg/dag/TeV/
                       # dBA/dBV/ksi/nCi/pCi/mBq/uBq/nBq/mkat/
                       # ukat/nkat ka niyam hi nahi tha, professor
                       # akshar-akshar bolta tha.
                       ("mPa", "millipascal"),
                       ("uPa", "micropascal"),
                       ("nPa", "nanopascal"),
                       ("mHz", "millihertz"),
                       ("uHz", "microhertz"),
                       ("GV", "gigavolt"),
                       ("GN", "giganewton"),
                       ("pN", "piconewton"),
                       ("fN", "femtonewton"),
                       ("GS", "gigasiemens"),
                       ("MS", "megasiemens"),
                       ("hL", "hectolitre"),
                       ("cL", "centilitre"),
                       ("ML", "megalitre"),
                       ("GL", "gigalitre"),
                       ("pg", "picogram"),
                       ("cg", "centigram"),
                       ("dg", "decigram"),
                       ("hg", "hectogram"),
                       ("dag", "decagram"),
                       ("MWb", "megaweber"),
                       ("TeV", "tera electron volt"),
                       ("PeV", "peta electron volt"),
                       ("dBA", "decibel A weighted"),
                       ("dBV", "decibel volt"),
                       ("ksi", "kilo pounds per square inch"),
                       ("nCi", "nanocurie"),
                       ("pCi", "picocurie"),
                       ("mBq", "millibecquerel"),
                       ("uBq", "microbecquerel"),
                       ("nBq", "nanobecquerel"),
                       ("mkat", "millikatal"),
                       ("ukat", "microkatal"),
                       ("nkat", "nanokatal"),
                       # nV/pV/MA/GA/PW/EW/kH/kT/MT/fm/dm/dam/hm/
                       # nL/pL/daL/kt/Mt/pJ/klx/PiB/mK/uK/mrad/
                       # urad/km2/m2/cm2/mm2/km3/m3/cm3/mm3 ka
                       # niyam hi nahi tha, professor akshar-
                       # akshar bolta tha; kSv "k Sv", kCi "k Ci",
                       # MCi "M Ci" banta tha.
                       ("nV", "nanovolt"),
                       ("pV", "picovolt"),
                       ("MA", "megaampere"),
                       ("GA", "gigaampere"),
                       ("PW", "petawatt"),
                       ("EW", "exawatt"),
                       ("kH", "kilohenry"),
                       ("kT", "kilotesla"),
                       ("MT", "megatesla"),
                       ("kSv", "kilosievert"),
                       ("kCi", "kilocurie"),
                       ("MCi", "megacurie"),
                       ("fm", "femtometre"),
                       ("dm", "decimetre"),
                       ("dam", "decametre"),
                       ("hm", "hectometre"),
                       ("nL", "nanolitre"),
                       ("pL", "picolitre"),
                       ("daL", "decalitre"),
                       ("kt", "kilotonne"),
                       ("Mt", "megatonne"),
                       ("pJ", "picojoule"),
                       ("klx", "kilolux"),
                       ("PiB", "pebibyte"),
                       ("mK", "millikelvin"),
                       ("uK", "microkelvin"),
                       ("mrad", "milliradian"),
                       ("urad", "microradian"),
                       ("km2", "square kilometre"),
                       ("m2", "square metre"),
                       ("cm2", "square centimetre"),
                       ("mm2", "square millimetre"),
                       ("km3", "cubic kilometre"),
                       ("m3", "cubic metre"),
                       ("cm3", "cubic centimetre"),
                       ("mm3", "cubic millimetre")):
        # Ikai ke baad wala sankshipt dot bhi khao jab aage chhota
        # shabd ho (5 kg. chawal), warna vaakya ka dot bacha rahe.
        # Ank se pehle akshar ho to wo subscript hai, ikai ki
        # matra nahi: F = G m1 m2 mein "1 m2" square metre ban
        # jata tha. 50 m2 / 5 kg mein ank se pehle akshar nahi
        # hota, ve nahi phanste.
        text = re.sub(r"(?<![A-Za-z])(\d)\s*" + abbr + r"\.(?=\s+[a-z])",
                      r"\1 " + word, text)
        text = re.sub(r"(?<![A-Za-z])(\d)\s*" + abbr + r"\b",
                      r"\1 " + word, text)
    # IPv4/IPv6 bhi camelCase se pehle: warna "I Pv4" banta tha.
    text = re.sub(r"\bIPv(4|6)\b", r"I P version \1", text)
    # IPv6 address ka colon C++ scope / anupaat ban jata tha:
    # fe80::1 "fe80 scope 1", 2001:db8::1/64 "2001:db8 scope 1
    # by 64", poora 8-group roop "2001 anupaat 0db8..." bolta
    # tha. Networking mein colon bolte hain, isliye asal IPv6
    # (8 group, ya :: wala compressed jismein kisi group mein
    # ank ho) ko "colon/double colon/slash prefix" bolo.
    # std::cout, a:b::c:d anupaat, dead::beef (ank nahi),
    # ::abc() function, a[::2] slice, MAC aur samay 10:30
    # nahi phanste. Prefix 0-128 se bada ho to slash nahi
    # banta, address phir bhi colon mein bolta hai.
    def _ipv6_repl(m):
        _addr, _prefix = m.group(1), m.group(2)
        _spoken = _addr.replace("::", " double colon ") \
                       .replace(":", " colon ")
        if _prefix is not None and int(_prefix) <= 128:
            _spoken += " slash " + _prefix
        elif _prefix is not None:
            _spoken += "/" + _prefix
        return _spoken

    text = re.sub(r"(?<![0-9A-Fa-f:])"
                  r"((?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4})"
                  r"(?:/(\d{1,3}))?(?![0-9A-Fa-f:])",
                  _ipv6_repl, text)

    def _ipv6_short_repl(m):
        _groups = [g for g in m.group(1).split(":") if g]
        # Sirf ankon wala 2:3::4:6 roop anupaat-samaanata hai,
        # IPv6 nahi (usmein aam taur par hex akshar hote hain).
        if re.fullmatch(r"\d+:\d+::\d+:\d+", m.group(1)):
            return m.group(0)
        if len(_groups) > 7 or not any(
                any(c.isdigit() for c in g) for g in _groups):
            return m.group(0)
        return _ipv6_repl(m)

    text = re.sub(r"(?<![\w\[:])"
                  r"((?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4})*)?"
                  r"::(?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4})*)?)"
                  r"(?:/(\d{1,3}))?(?![0-9A-Fa-f:(])",
                  _ipv6_short_repl, text)
    # Akela :: (unspecified address) sirf shabdon ke beech mein;
    # a[::] slice bracket ke andar hai, woh nahi phansta.
    text = re.sub(r"(?<=\s)::(?=\s|$)", "double colon", text)
    # Combinatorics notation galat bolta tha: n! / (n+1)! ka "!"
    # vaise ka vaisa bachta tha (sirf "5! =" wala roop tha),
    # C(n, r) / P(n, r) bracket samet bachte the aur nCr camelCase
    # se "n Cr" ban jata tha. Ab n C r / n P r aur ganit wale
    # sandarbh mein factorial shabdon mein. P(A, B) probability,
    # aam vaakya ka "bahut badhiya!" aur "(bahut badhiya)!" nahi
    # phanste: C/P ke arg n/r/k ya ank hi hon, factorial ke baad
    # operator/band chinh ya Hindi jod-shabd ho.
    # C(n, n-r) / C(10, 10-3) mein dusra arg expression hai;
    # pehle "C of n,n minus r" / "10 se 3" (range wala se)
    # bolta tha. Yahan se ka matlab minus hai.
    def _comb_repl(m):
        arg2 = re.sub(r"\s*(?:-|se)\s*", " minus ", m.group(3))
        arg2 = re.sub(r"\s*\+\s*", " plus ", arg2)
        return "%s %s %s" % (m.group(2), m.group(1),
                             arg2.strip())
    text = re.sub(r"\b([CP])\(\s*(n|N|\d+)\s*,\s*"
                  r"((?:r|k|R|K|\d+)(?:\s*(?:[-+]|se)\s*"
                  r"(?:r|k|R|K|\d+))?)\s*\)",
                  _comb_repl, text)
    text = re.sub(r"\b([CP]) of (n|N|\d+)\s*,\s*"
                  r"((?:n|N|r|k|R|K|\d+)(?:\s*(?:minus|plus|[-+])\s*"
                  r"(?:n|N|r|k|R|K|\d+))?)\b",
                  _comb_repl, text)
    # Class/Section/bus/room/train ke baad wala 10C2/5C2
    # kaksha/route ka naam hai, combination nahi; use vaise
    # hi chhodo (coulomb bhi nahi banta, C ke baad ank hai).
    text = re.sub(r"(?<!Class )(?<!class )(?<!Section )"
                  r"(?<!section )(?<!bus )(?<!Bus )"
                  r"(?<!room )(?<!Room )(?<!train )"
                  r"(?<!Train )\b(n|N|\d+)([CP])"
                  r"(r|k|R|K|\d+)\b", r"\1 \2 \3", text)
    text = re.sub(r"\(\s*([\w\s+\-*/^]{1,30}?)\)!",
                  lambda m: "(%s) factorial" % m.group(1)
                  if re.search(r"\d|[+\-*/^]", m.group(1))
                  or re.fullmatch(r"[A-Za-z]", m.group(1).strip())
                  else m.group(0), text)
    # Chipka factorial-guna: r!(n-r)! "r factorial of n minus
    # r factorial" (guna ki jagah of) aur 2!3! mein pehla !
    # vaise ka vaisa bolta tha. Factorial ke turant baad
    # bracket ya dusra factorial ho to beech mein guna bolo.
    # Aam vaakya ka "!" ek-akshar/ank ke baad chipka nahi
    # hota, woh nahi phansta.
    text = re.sub(r"\b(\d+|[a-zA-Z])!(?=\()",
                  r"\1 factorial guna ", text)
    text = re.sub(r"\b(\d+|[a-zA-Z])!(?=(?:\d+|[a-zA-Z])!)",
                  r"\1 factorial guna ", text)
    text = re.sub(r"\b(\d+|[a-zA-Z])!(?=\s*(?:[+\-*/^=<>(),.;:]|$)"
                  r"|\s+(?:hai|hota|ka|ko|se|mein|aur|by)\b)",
                  r"\1 factorial", text)
    # camelCase/PascalCase naam tod kar bolo: StudentRecord aur
    # HTTPRequest professor ek saans mein ajeeb bolta tha.
    text = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    text = re.sub(r"(?<=[a-z])(?=[A-Z][a-z])", " ", text)
    # Prose wala double-dash decrement ban jata tha: "Wait-- pehle"
    # professor "Wait decrement pehle" bolta tha, "Ruko--pehle" aur
    # "yeh -- dash" chipke reh jate the, aur "pages 10--20" range
    # bhi vaise ka vaisa tha. Ye niyam postfix decrement se pehle
    # hai, lekin code wala roop nahi phansta: i--/x-- ek-akshar
    # hai, count-- hai/total-- matlab mein agla shabd prose-suchi
    # mein nahi hai, totalCount--/total_count-- camel/snake split
    # ke baad bhi decrement hi rehta hai, git --version CLI flag
    # upar pehle hi ban chuka hai (usmein -- ke baad space nahi
    # hota), aur a -- b ek-akshar wala joda chhua nahi jata.
    # Ank-range "se" banti hai (10--20, 2020--2024), lekin barabar
    # ke pehle wala 10--5=15 ganit wala roop nahi phansta.
    text = re.sub(r"(\d)\s*--\s*(\d)(?!\s*(?:=|barabar))", r"\1 se \2", text)
    text = re.sub(
        r"\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)"
        r"\s*--\s*"
        r"(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b",
        r"\1 se \2", text)
    # Ek hyphen wala din/mahina range bhi vaise ka vaisa bachta
    # tha: Monday-Friday class, Mon-Fri khula, Jan-Feb exam,
    # January-February, June-July chhutti — awaaz hyphen ko
    # minus jaisa padh sakti thi. Dono taraf din ya mahina ho
    # tabhi "se" banta hai; well-known/e-mail nahi phanste.
    _day = (r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|"
            r"Sunday|Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun)")
    text = re.sub(r"\b(%s)\s*-\s*(%s)\b" % (_day, _day),
                  r"\1 se \2", text)
    _month = (r"(?:January|February|March|April|May|June|July|"
              r"August|September|October|November|December|"
              r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)")
    text = re.sub(r"\b(%s)\s*-\s*(%s)\b" % (_month, _month),
                  r"\1 se \2", text)
    # Mobile network 5G/4G/3G chipka bachta tha (3D "3 D" banta
    # hai); bada G hi network hai, chhota 5g gram hi rehta hai.
    text = re.sub(r"\b([2-6])G\b", r"\1 G", text)
    # Triple-dash bhi prose rukna hai: Wait---pehle, yeh --- dash.
    # Akeli --- wali line markdown ki rekha hai, bolni nahi hai.
    text = re.sub(r"(?m)^\s*-{3,}\s*$", "", text)
    text = re.sub(r"([A-Za-z]{2,})\s*---\s*([A-Za-z]{2,})",
                  r"\1, \2", text)
    # Dono taraf space wala -- prose hai: yeh -- dash, Note -- yeh.
    text = re.sub(r"([A-Za-z]{2,})\s+--\s+([A-Za-z]{2,})",
                  r"\1, \2", text)
    # Chipka shabd--shabd bhi prose hai jab dono lambe shabd hon:
    # samjho--yeh, hello--world, ruko--pehle. Code ka count--total
    # vaise bhi sahi syntax nahi hai; count-- ; semicolon wala
    # roop ismein nahi aata kyunki -- ke baad shabd chipka nahi hai.
    text = re.sub(r"\b([a-z]{3,})--([a-z]{3,}|[A-Z][a-z]{2,})\b",
                  r"\1, \2", text)
    # Vaakya kholne wale shabd aur prose agla-shabd: Wait-- pehle,
    # Note-- yeh, Ruko--pehle, samjho-- phir. Student-- record aur
    # count-- hai ismein nahi phanste kyunki na pehla shabd suchi
    # mein hai na agla.
    _prose_next = (r"(?:pehle|phir|yeh|woh|lekin|aur|toh|bhi|"
                   r"doston|bachcho|samjho|dekho|suno|ruko)")
    text = re.sub(r"\b([A-Za-z]{3,})--\s+(" + _prose_next + r")\b",
                  r"\1, \2", text, flags=re.I)
    text = re.sub(r"\b([A-Z][a-z]{2,})--(" + _prose_next + r")\b",
                  r"\1, \2", text, flags=re.I)
    text = re.sub(
        r"\b(wait|note|remember|listen|look|ruko|dekho|suno|"
        r"samjho|dhyaan|hello|doston|bachcho|arre|achha)--\s+",
        r"\1, ", text, flags=re.I)
    # #include <bits/stdc++.h> increment wale niyam se pehle pakdo,
    # warna stdc++ "stdc increment" ban kar header toot jata tha.
    text = re.sub(r"#include\s*[<\"]([\w./+-]+)[>\"]",
                  lambda m: "hash include " + m.group(1)
                  .replace(".", " dot ").replace("/", " slash ")
                  .replace("+", " plus "), text)
    text = re.sub(r"\b([a-zA-Z]\w*)\+\+(?=[\s;,.\)]|$)", r"\1 increment", text)
    text = re.sub(r"\b([a-zA-Z]\w*)--(?=[\s;,.\)]|$)", r"\1 decrement", text)
    # Factorial sirf ganit wale sandarbh mein: "5! = 120" / "n! factorial".
    # Aam vaakya ka "!" (bahut badhiya!) aise hi rehta hai.
    text = re.sub(r"\b(\d+|[a-zA-Z])!\s+factorial\b", r"\1 factorial", text, flags=re.I)
    text = re.sub(r"\b(\d+|[a-zA-Z])!(?=\s*=)", r"\1 factorial", text)
    # Shabd ke saath wahi chinh dohra bolta tha: inverse
    # A^-1 "inverse A inverse", transpose A^T, factorial
    # n! bhi. Chinh shabdon mein badal chuka hai, isliye
    # inverse of A roop rakho; akela A^-1/A^T/n! aur
    # inverse of A nahi phanste.
    text = re.sub(
        r"\b(inverse|transpose|factorial)(?:\s+of)?\s+"
        r"([A-Za-z]|\d+)\s+\1\b",
        r"\1 of \2", text, flags=re.I)
    # Bracket wala chhota operand bhi dohra bolta tha:
    # inverse (AB)^-1 "inverse (AB) inverse", transpose
    # (A)^T, factorial (n)! bhi. Bracket hata kar
    # "inverse of AB" bolo; bada bracket-operand roop
    # aakhri safai mein saaf hota hai.
    text = re.sub(
        r"\b(inverse|transpose|factorial)(?:\s+of)?\s+"
        r"\(([A-Za-z0-9]+)\)\s+\1\b",
        r"\1 of \2", text, flags=re.I)
    # Logical NOT: !flag / !(a>b) ka "!" vaise ka vaisa bachta tha,
    # professor use bolta hi nahi tha. "!=" upar pehle hi hat chuka
    # hai; factorial/exclamation mein "!" ke baad shabd chipka nahi
    # hota, isliye sirf shabd/bracket se chipka "!" not banta hai.
    text = re.sub(r"(?<![\w!])!(?=[A-Za-z(])", "not ", text)
    # Anupaat-samaanata a:b::c:d / 2:3::4:6 mein "::" C++ scope
    # ban jata tha ("a anupaat b scope c anupaat d"), jabki matlab
    # "a anupaat b barabar c anupaat d" hai. Sirf ek-akshar/ank
    # operand wala poora proportion roop pakdo; std::cout /
    # Math::sqrt scope hi rahen.
    text = re.sub(r"\b([A-Za-z]|\d+(?:\.\d+)?)\s*:\s*"
                  r"([A-Za-z]|\d+(?:\.\d+)?)\s*::\s*"
                  r"([A-Za-z]|\d+(?:\.\d+)?)\s*:\s*"
                  r"([A-Za-z]|\d+(?:\.\d+)?)\b",
                  r"\1 anupaat \2 barabar \3 anupaat \4", text)
    # Interval ke bracket matlab rakhte hain: [0, 1] band aur
    # (0, 1) khula antaral hai, lekin bracket gayab/vaise ke
    # vaise bachte the. Sirf interval/antaral shabd ke saath
    # wala roop badlo; list [1, 2, 3] aur coordinate (2, 3)
    # nahi phanste.
    text = re.sub(r"\b(interval|antaral)\s*\[\s*([^,\]]{1,20}),"
                  r"\s*([^\]]{1,20})\]",
                  r"\1 \2 se \3 tak band", text, flags=re.I)
    text = re.sub(r"\b(interval|antaral)\s*\(\s*([^,)]{1,20}),"
                  r"\s*([^)]{1,20})\)",
                  r"\1 \2 se \3 tak khula", text, flags=re.I)
    # Mean wala x-bar hyphen ke saath bachta tha; "x bar" bolo.
    # x-bar chart bhi vaise hi sahi padha jata hai.
    text = re.sub(r"\b([A-Za-z])-bar\b", r"\1 bar", text)
    # C++ scope resolution: std::cout / Math::sqrt ka "::" vaise ka
    # vaisa bachta tha. Samay (10:30) aur ratio wala ek colon alag
    # hai, ye niyam sirf double colon par lagta hai.
    text = re.sub(r"(?<=\w)::(?=\w)", " scope ", text)
    text = re.sub(r"(?<![\w:])::(?=\w)", "scope ", text)
    # JS optional chaining / nullish aur bitwise NOT ka niyam hi nahi
    # tha: user?.name aur value ?? 0 vaise ke vaise bachte the, ~x ka
    # "~" chup-chaap gayab ho jata tha. "??" sirf code wale roop mein
    # (dono taraf chipka, ya dono taraf space) badlo taaki vaakya ka
    # "kya hua?? batao" na phanse; "~5" lagbhag wala pehle hat chuka
    # hai, isliye "~" ke baad shabd/bracket ho tabhi bitwise not.
    # Optional call/index mein bracket bachte the:
    # func?.() "func optional chain ()", func?.(x, y)
    # "optional chain (x, y)", obj?.['key'] mein quote
    # prime banta tha. ?. ke turant baad wala call/index
    # pehle shabdon mein bolo (ek star nested bracket
    # samet); obj?.method() / obj?.name aam optional
    # chain hi rahen, ternary a ? b : c nahi phansta.
    text = re.sub(r"(?<=[\w)\]])\?\.\(\s*\)",
                  " optional call", text)
    text = re.sub(r"(?<=[\w)\]])\?\.\(\s*"
                  r"((?:[^()\n]|\([^()\n]*\))+?)\s*\)",
                  r" optional call of \1", text)
    text = re.sub(r"(?<=[\w)\]])\?\.\[\s*['\"]?([^'\"\]\n]+?)"
                  r"['\"]?\s*\]",
                  r" optional index \1", text)
    text = re.sub(r"(?<=[\w)\]])\?\.(?=[A-Za-z_(\[])", " optional chain ", text)
    text = re.sub(r"(?<=\w)\?\?(?=\w)", " nullish coalescing ", text)
    text = re.sub(r"(?<=[\w)\]]) \?\? (?=[\w(\[\"'])",
                  " nullish coalescing ", text)
    text = re.sub(r"(?<![\w~])~(?=[A-Za-z(])", "bitwise not ", text)
    # log10(100) / log_10(100) / log_{10}(100) mein bracket
    # bachta tha ("log base 10(100)"); ank wale base par
    # bracket ko "of" bolo, jaise log_a(x) pehle se bolta hai.
    text = re.sub(r"\blog base ([A-Za-z0-9]+)\s*"
                  r"\(([^()]{1,40})\)",
                  r"log base \1 of \2", text, flags=re.I)
    text = re.sub(r"\blog_(\d+)\s*\(([^()]{1,40})\)",
                  r"log base \1 of \2", text, flags=re.I)
    text = re.sub(r"\blog\s*(2|10)\s*\(([^()]{1,40})\)",
                  r"log base \1 of \2", text, flags=re.I)
    text = re.sub(r"\blog_(\d+)\b", r"log base \1", text, flags=re.I)
    text = re.sub(r"\blog\s*(2|10)\b", r"log base \1", text, flags=re.I)
    # Function ke bracket professor na bole: sqrt(16) "square root
    # of (16)" banta tha, band bracket bhi bachta tha. Saada arg
    # (bina nested bracket) ho to dono bracket hatao; nested ho to
    # purana khula-bracket wala roop fallback rahe.
    text = re.sub(r"\bln\s*\(([^()]*)\)", r"natural log of \1", text)
    text = re.sub(r"\bln\s*\(", "natural log of ", text)
    # Bina bracket ln 2 / ln x / ln2 mein ln vaise ka vaisa
    # bachta tha. Ank/akshar se pehle wala ln natural log bolo;
    # ln' prime wala roop baad ke prime niyam ke liye bacha hai
    # kyunki uske baad ank/akshar nahi, prime hai.
    text = re.sub(r"\bln\s*(?=[\dA-Za-z])", "natural log ", text)
    text = re.sub(r"\bsqrt\s*\(([^()]*)\)", r"square root of \1",
                  text, flags=re.I)
    text = re.sub(r"\bsqrt\s*\(", "square root of ", text, flags=re.I)
    text = re.sub(r"\bcbrt\s*\(([^()]*)\)", r"cube root of \1",
                  text, flags=re.I)
    text = re.sub(r"\bcbrt\s*\(", "cube root of ", text, flags=re.I)
    # Bina bracket sqrt2 / sqrt16 / sqrtx / cbrt8 chipke bachte
    # the (ln2 wala niyam tha, sqrt ka nahi). Ank ya akela
    # akshar chipka ho tabhi kholo; sqrtxy jaisa naam na phanse.
    text = re.sub(r"\bsqrt\s*(?=\d)", "square root of ", text,
                  flags=re.I)
    text = re.sub(r"\bsqrt(?=[A-Za-z]\b)", "square root of ", text,
                  flags=re.I)
    text = re.sub(r"\bcbrt\s*(?=\d)", "cube root of ", text,
                  flags=re.I)
    text = re.sub(r"\bcbrt(?=[A-Za-z]\b)", "cube root of ", text,
                  flags=re.I)
    # and/or ko slash wala niyam "and by or" bana deta tha.
    text = re.sub(r"\band\s*/\s*or\b", "and or", text, flags=re.I)
    # Scientific notation: 1.5e-3 ko professor akshar-akshar na
    # bole. Bada E bhi chalta hai (2E5, 1.5E+10 pehle vaise ke
    # vaise bachte the); Section 5E / Class 10E nahi phanste
    # kyunki E ke baad ank chahiye.
    text = re.sub(r"\b(\d+(?:\.\d+)?)[eE]([+-]?\d+)\b",
                  r"\1 guna 10 power \2", text)
    # Ratio wala colon shabdon mein; samay (10:30) aise hi rehta hai.
    text = re.sub(r"\b(ratio|anupaat)\s+(\d+)\s*:\s*(\d+)\b",
                  r"\1 \2 anupaat \3", text, flags=re.I)
    text = re.sub(r"\b(\d+)\s*:\s*(\d+)\s+(ratio|anupaat)\b",
                  r"\1 anupaat \2", text, flags=re.I)
    # Khel ka score wala colon bhi bachta tha: score 3:2,
    # 3:2 se jeeta. Sirf score/result/match shabd ke saath ya
    # jeet/haar se pehle badlo, taaki samay 3:45 na phanse.
    text = re.sub(r"\b(score|result|match)\s+(\d{1,2})\s*:\s*"
                  r"(\d{1,2})\b", r"\1 \2, \3", text, flags=re.I)
    text = re.sub(r"\b(\d{1,2})\s*:\s*(\d{1,2})\s+se\s+"
                  r"(jeeta|jeeti|jeet|haara|haari|haar)\b",
                  r"\1, \2 se \3", text, flags=re.I)
    # 50:50 chance / 1:2 chance wala colon bhi bachta tha; barabar
    # ank wala (50:50) samay ho hi nahi sakta, aur chance/
    # probability/sambhavna ke saath wala bhi score jaisa bolo.
    # Samay 3:45 / 10:30 nahi phansta.
    text = re.sub(r"\b(\d{2,3})\s*:\s*\1\b", r"\1, \1", text)
    text = re.sub(r"\b(\d{1,2})\s*:\s*(\d{1,2})\s+"
                  r"(chance|probability|sambhavna)\b",
                  r"\1, \2 \3", text, flags=re.I)
    # Bina ratio shabd wala anupaat bhi colon ke saath bachta tha:
    # a:b = 3:4, 1:2:3 mein baanto, 100:200 ka ratio. Samay
    # (10:30, 3:45 pm, 10:30:45) aur score/chance upar ke
    # niyamon se pehle hi sambhal chuke hain, ve nahi phanste;
    # dusra hissa do-ank ka aur samay jaisa ho to colon rakho.
    def _ratio3(m):
        a, b, c = m.group(1), m.group(2), m.group(3)
        if (len(b) == 2 and len(c) == 2 and int(a) <= 23
                and int(b) <= 59 and int(c) <= 59):
            return m.group(0)
        return a + " anupaat " + b + " anupaat " + c

    text = re.sub(r"\b(\d+):(\d+):(\d+)\b", _ratio3, text)
    text = re.sub(r"\b([A-Za-z]):([A-Za-z]):([A-Za-z])\b",
                  r"\1 anupaat \2 anupaat \3", text)
    text = re.sub(r"\b([A-Za-z]):([A-Za-z])\b",
                  r"\1 anupaat \2", text)
    text = re.sub(r"\b([A-Za-z]):(\d+)\b(?!\s*:)",
                  r"\1 anupaat \2", text)
    text = re.sub(r"(?<!:)\b(\d+):([A-Za-z])\b",
                  r"\1 anupaat \2", text)

    def _ratio2(m):
        a, b = m.group(1), m.group(2)
        if len(b) == 2 and int(a) <= 23 and int(b) <= 59:
            return m.group(0)
        return a + " anupaat " + b

    text = re.sub(r"(?<![\d:])(\d+):(\d+)(?![\d:])", _ratio2, text)
    # 99%ile "99 percent ile" banta tha; %ile percentile hai.
    text = re.sub(r"(\d)\s*%ile\b", r"\1 percentile", text,
                  flags=re.I)
    # Bharatiya/paschimi ank-samuh ke comma (1,00,000 / 1,000,000)
    # awaaz mein rukawat bante the; samuh wale comma hata do.
    # Bina samuh wali list (10, 20 / 1,2) nahi phansti kyunki
    # aakhiri samuh teen ank ka chahiye.
    text = re.sub(r"(?<![\d,])\d{1,3}(?:,\d{3})+(?![\d,])",
                  lambda m: m.group(0).replace(",", ""), text)
    text = re.sub(r"(?<![\d,])\d{1,2}(?:,\d{2})*,\d{3}(?![\d,])",
                  lambda m: m.group(0).replace(",", ""), text)
    # Number system literals shabdon mein: 0xFF / 0b1010 / 0o17
    # professor akshar-akshar bolta tha, aur 0X1A ka A ampere ban
    # jata tha. Binary/octal ank alag-alag bolo, poora number nahi.
    # Label pehle se likha ho ("hex 0x1F", "binary 0b1010",
    # "octal: 0o17") to "hex hex" dohra banta tha; tab likha
    # label hi rakho, vistaar wala shabd mat jodo.
    text = re.sub(r"\b(hexadecimal|hex)(\s*:?\s*)0[xX]([0-9A-Fa-f]+)\b",
                  lambda m: m.group(1) + " "
                  + ", ".join(m.group(3).upper()), text, flags=re.I)
    text = re.sub(r"\b(binary)(\s*:?\s*)0[bB]([01]+)\b",
                  lambda m: m.group(1) + " "
                  + " ".join(m.group(3)), text, flags=re.I)
    text = re.sub(r"\b(octal)(\s*:?\s*)0[oO]([0-7]+)\b",
                  lambda m: m.group(1) + " "
                  + " ".join(m.group(3)), text, flags=re.I)
    text = re.sub(r"\b0[xX]([0-9A-Fa-f]+)\b",
                  lambda m: "hex " + ", ".join(m.group(1).upper()), text)
    text = re.sub(r"\b0[bB]([01]+)\b",
                  lambda m: "binary " + " ".join(m.group(1)), text)
    text = re.sub(r"\b0[oO]([0-7]+)\b",
                  lambda m: "octal " + " ".join(m.group(1)), text)
    # ~ wala lagbhag chupchaap gayab ho jata tha: ~50 / n ~ 100.
    text = re.sub(r"~\s*(?=\d)", "lagbhag ", text)
    text = re.sub(r"(?<=\w)\s*~\s*(?=\w)", " lagbhag ", text)
    # Code ka #include aur beech vaakya ka #shabd hash bolo; line
    # ki shuruaat wala markdown heading (# Heading) aisa hi rahe.
    text = re.sub(r"(?m)^#(include|define|pragma|import|ifdef|ifndef|"
                  r"endif|elif|else|undef|error|warning|line)\b",
                  r"hash \1", text)
    text = re.sub(r"(?<=\s)#(?=[A-Za-z])", "hash ", text)
    # Text ki bilkul shuruaat wala chipka hashtag (#physics
    # padho / #PhysicsNotes) upar wale niyam se bachta tha
    # kyunki pehle space nahi hai, aur aakhri safai # hata
    # deti thi — hash gayab. Shuruaat mein bhi hash bolo;
    # "# Heading" mein # ke baad space hai, wo markdown
    # heading hi rehta hai. Dusri line wala hashtag pehle
    # se hash bolta hai (newline space gin-ta hai).
    text = re.sub(r"^#(?=[A-Za-z])", "hash ", text)
    # Item #5 / Rank #1 / #2 wala mein # chupchaap gayab ho jata
    # tha, sirf ank bachta tha. Ank se pehle wala # "number" bolo.
    # Pehle se number/No. likha ho to dohra mat bolo (No. ka
    # vistaar baad mein hota hai). Hex rang (#fff/#ff0000) aur
    # C# upar pehle hi badal chuke hain; shabd se chipka # (URL
    # fragment page#5, 1#2) nahi phansta.
    text = re.sub(r"(?i)\b(number|nambar|no\.)\s*:?\s+#\s?(?=\d)",
                  r"\1 ", text)
    text = re.sub(r"(?<!\w)#\s?(?=\d)", "number ", text)
    # #include <stdio.h> / "myheader.h" ke bracket professor
    # "chhota hai ... bada hai" bolta tha; header ka naam hi bolo,
    # dot aur slash shabdon mein (bits/stdc++.h bhi).
    text = re.sub(r"\bhash include\s*[<\"]([\w./+-]+)[>\"]",
                  lambda m: "hash include " + m.group(1)
                  .replace(".", " dot ").replace("/", " slash "), text)
    # Big-O notation professor "O bracket" na bole: O(n log n) ko
    # "big O of n log n" bolo. Sirf bade O ke baad bracket ho tabhi.
    text = re.sub(r"\bO\(\s*([^()]*?)\s*\)", r"big O of \1", text)
    text = re.sub(r"\bO\(\s*", "big O of ", text)
    # Session wala saal 2024-25 range nahi hai: "2024 se 25"
    # galat banta tha, professor "2024 25" bolta hai. Sirf agle
    # saal wala chhota roop (2024-25, 1999-00) pakdo; 2024-26
    # ya 2024-2025 range "se" hi rehta hai, spaces wala hyphen
    # ghataav hai, wo nahi phansta. En/em dash par spaces chalegi.
    def _session_year(match):
        first, second = match.groups()
        if int(second) != (int(first) + 1) % 100:
            return match.group(0)
        if second == "00":
            second = str(int(first) + 1)
        return first + " " + second
    text = re.sub(r"\b((?:19|20)\d\d)(?:-|\s*[\u2013\u2014]\s*)"
                  r"(\d{2})\b", _session_year, text)
    # Ganit ghataav range-niyam se pehle pakdo: y = x^2-4x+4
    # "x square se 4x", a^2-9 "a square se 9", k = 10-3
    # "k barabar 10 se 3" aur 10-3-2 = 5 mein pehla hyphen
    # vaise ka vaisa bachta tha. Power ke baad wala ank-hyphen-
    # ank, barabar ke turant baad wala (ek-akshar/answer/result/
    # total/difference LHS par hi, range/pages = 10-20 nahi
    # phansta), operator ke baad wala aur ank-ank-ank chain
    # (date 2026-12-21 nahi) ghataav hai. pages/chapter/range/
    # marks/age wala aam 10-20 range hi rehta hai.
    text = re.sub(r"(\^|\*\*)\s*(\d+)-(\d+)",
                  r"\1\2 minus \3", text)
    text = re.sub(
        r"\b(?:[A-Za-z]|[A-Za-z]\([^()]{1,10}\)|answer|result|"
        r"value|total|difference|antar)\s*=\s*(\d+)-(\d+)"
        r"(?![-\d])",
        lambda m: m.group(0).rsplit("-", 1)[0]
        + " minus " + m.group(2), text, flags=re.I)
    text = re.sub(r"(?<=[+*/])(\d+)-(\d+)(?![-\d])",
                  r"\1 minus \2", text)
    text = re.sub(
        r"(?<![\d-])(\d{1,3})-(\d{1,3})-(\d{1,3})(?![-\d])",
        r"\1 minus \2 minus \3", text)
    # Matrix-vector guna Av = λv / Ax = b mein Av/Ax chipka
    # ek shabd bolta tha. Barabar ke baayein bade+chhote akshar
    # aur daayein akela akshar ya λ wala wahi akshar ho tabhi
    # alag bolo; Ab/By jaise aam shabd, Tv band karo, Ax
    # kulhadi, Mv millivolt (barabar nahi) nahi phanste.
    # Eigen/matrix/vector wali line mein bina barabar wala
    # product Av bhi alag bolo.
    _av_skip = {"Ab", "By", "In", "On", "At", "As", "Be",
                "Do", "Go", "If", "Is", "It", "Me", "My",
                "No", "Of", "Or", "So", "To", "Up", "Us", "We"}
    text = re.sub(
        r"\b([A-Z])([a-z])(\s*=\s*(?:λ\s*\2|[a-z](?![A-Za-z])))",
        lambda m: m.group(0) if m.group(1) + m.group(2)
        in _av_skip else "%s %s%s" % m.groups(), text)
    text = "\n".join(
        re.sub(r"\b([A-Z])([a-z])(?![A-Za-z])",
               lambda m: m.group(0) if m.group(1) + m.group(2)
               in _av_skip else "%s %s" % m.groups(), line)
        if re.search(r"\b(eigen\w*|matrix|vector)\b", line, re.I)
        else line
        for line in text.split("\n"))
    # Ank range 10-20 ko "10 se 20" bolo; date (2026-12-07) aur
    # ghataav (10 - 20, spaces ke saath) aise hi rehte hain.
    # Barabar se pehle wala 10-3=7 range nahi, ghataav hai.
    text = re.sub(r"(?<![\d-])(\d+)-(\d+)(?![-\d])(?!\s*(?:=|barabar))",
                  r"\1 se \2", text)
    # x-axis/y-axis ka hyphen professor na bole.
    text = re.sub(r"\b([xyzXYZ])-axis\b", r"\1 axis", text)
    # URL query ka ? chipka rehta tha: page?x=1 / ?q=hello /
    # search?q=physics&page=2 mein ? sawal wala sur ban jata tha
    # aur param chipak jata tha. Param= ke pehle wala ? "question
    # mark" bolo; aam sawal (kya haal hai? theek / what? x=5)
    # mein ? ke baad space hota hai, wo nahi phansta. Ternary
    # a?b:c aur optional chain a?.b upar pehle hi badal chuke.
    # URL fragment ka # bhi chupchaap gayab hota tha:
    # example.com#top / page#section / room#5 mein sirf shabd
    # bachta tha. Shabd se chipka # "hash" bolo; C#, hex rang,
    # hashtag aur Item #5 upar pehle hi badal chuke hain.
    text = re.sub(r"\?(?=[A-Za-z_][\w-]*=)", " question mark ", text)
    text = re.sub(r"(?<=\w)#(?=[A-Za-z0-9])", " hash ", text)
    text = text.replace("=", " barabar ").replace("+", " plus ")
    # i.e./e.g./viz. ke saath unka matlab-shabd pehle se likha ho
    # to dohra mat bolo: "i.e. matlab" / "matlab, i.e." dono
    # "matlab matlab" bante the, "e.g. jaise ki" / "for example
    # e.g." bhi dohre. Aakhri dot na ho (i.e, / e.g jaise) tab
    # bhi kholo, warna "i dot e" banta tha. Sirf abbr ho to
    # purana vistaar: i.e./viz. = matlab, e.g. = for example.
    _matlab_shabd = r"(?:matlab|arthaath|arthat|that\s+is)"
    # Akela "example" bhi: "e.g. example dekho" /
    # "example e.g. dekho" "for example example" bante the.
    _example_shabd = (r"(?:for\s+example|for\s+instance|"
                      r"jaise\s+ki|jaise|example\s+ke\s+taur\s+par|"
                      r"udaharan\s+ke\s+taur\s+par|udaharan|example)")
    text = re.sub(r"\b(?:i\.e|viz)\.?\s*[,:\s]\s*(" + _matlab_shabd +
                  r")\b", r"\1", text, flags=re.I)
    text = re.sub(r"\b(" + _matlab_shabd +
                  r")\s*[,:\s]\s*(?:i\.e|viz)\.?(?![A-Za-z])",
                  r"\1", text, flags=re.I)
    text = re.sub(r"\be\.g\.?\s*[,:\s]\s*(" + _example_shabd +
                  r")\b", r"\1", text, flags=re.I)
    text = re.sub(r"\b(" + _example_shabd +
                  r")\s*[,:\s]\s*e\.g\.?(?![A-Za-z])",
                  r"\1", text, flags=re.I)
    text = re.sub(r"\be\.g\.?(?![A-Za-z])", "for example", text,
                  flags=re.I)
    text = re.sub(r"\b(?:i\.e|viz)\.?(?![A-Za-z])", "matlab", text,
                  flags=re.I)
    # a.m./p.m. ka niyam neeche (line ~2790) tha lekin usse pehle
    # wala dot-niyam inhe "a dot m" bana deta tha, isliye samay
    # wale roop yahin pehle kholo; aakhri dot na ho (5 p.m tak)
    # tab bhi. Bade akshar wale bindu-sankshipt (U.S.A., U.P.,
    # I.I.T.) bhi "U dot S dot A" bante the — akshar bolo.
    # Chhota x.y. (member/coordinate) dot hi rehta hai.
    text = re.sub(r"\ba\.m\.?(?![A-Za-z])", "AM", text, flags=re.I)
    text = re.sub(r"\bp\.m\.?(?![A-Za-z])", "PM", text, flags=re.I)
    # Bina dot wala samay bhi yahin pakdo: 3:45 pm / 3:45pm /
    # 10:30am mein neeche wala ikai-niyam pm ko picometre bana
    # deta tha ("3:45 picometre par"). Ghadi wala roop (1-12
    # ghante, 00-59 minute) hamesha samay hai. Sirf ghanta wala
    # roop (5 pm, 9am) tabhi samay maano jab aas-paas samay ka
    # shabd ho (subah/shaam/raat/dopahar pehle, ya baje/class/
    # lecture/exam/se/tak/noon/midnight baad mein) — warna
    # wavelength 500 pm / size 5 pm picometre hi rehta hai.
    text = re.sub(
        r"(?<![\d:])(1[0-2]|0?[1-9]):([0-5]\d)(?!\d)\s*([aApP])[mM]\b",
        lambda m: "%s:%s %sM" % (m.group(1), m.group(2),
                                 m.group(3).upper()), text)
    text = re.sub(
        r"\b(subah|shaam|raat|dopahar)\s+(1[0-2]|0?[1-9])\s*([aApP])[mM]\b",
        lambda m: "%s %s %sM" % (m.group(1), m.group(2),
                                 m.group(3).upper()), text,
        flags=re.I)
    text = re.sub(
        r"(?<![\d:])(1[0-2]|0?[1-9])\s*([aApP])[mM]"
        r"(?=\s+(?:baje|class|lecture|exam|se|tak|noon|midnight)\b)",
        lambda m: "%s %sM" % (m.group(1), m.group(2).upper()),
        text, flags=re.I)
    # Samay-range "9am-5pm / 10 am - 12 pm / 9:30am-11:30am" mein
    # upar wale niyam nahi lagte the (baad mein baje/class nahi),
    # isliye pm picometre ban jata tha ("9am-5 picometre").
    # Dono taraf am/pm ho to pakka samay hai — "se" bolo.
    # Akela ghanta+am (9am / 9 am) bhi hamesha samay hai, am
    # koi ikai nahi hai; akela pm upar wale sandarbh-niyam par
    # hi rehta hai taaki 500 pm picometre bacha rahe.
    def _time_range(m):
        def _t(h, mi, ap):
            return "%s%s %sM" % (h, ":" + mi if mi else "",
                                  ap.upper())
        return "%s se %s" % (_t(m.group(1), m.group(2),
                                 m.group(3)),
                             _t(m.group(4), m.group(5),
                                m.group(6)))
    text = re.sub(
        r"(?<![\d:])(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*([aApP])[mM]"
        r"\s*[-–—]\s*(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*([aApP])[mM]\b",
        _time_range, text)
    text = re.sub(r"(?<![\d:])(1[0-2]|0?[1-9])\s*[aA][mM]\b",
                  r"\1 AM", text)
    # Q1-Q5 / Q.1-Q.5 aur 9th-12th / 1st-3rd range mein hyphen
    # vaise ka vaisa bachta tha ("Question 1-Question 5",
    # "ninth-twelfth"); range hai, "se" bolo.
    def _q_range_repl(m):
        # IQR = Q3 - Q1 range nahi, quartile ka antar hai;
        # aas-paas IQR ho to quartile bolo (neeche wala
        # quartile niyam iske baad kabhi lagta hi nahi tha).
        if (m.group(1), m.group(2)) == ("3", "1") and re.search(
                r"\bIQR\b",
                text[max(0, m.start() - 40):m.end() + 40]):
            return "quartile 3 se quartile 1"
        return "Question %s se Question %s" % m.groups()
    text = re.sub(r"\bQ\.?\s*(\d+)\s*[-–—]\s*Q\.?\s*(\d+)\b",
                  _q_range_repl, text)
    # Hyphen wala question label Q-1/Q-2 "Q minus 1" bolta tha,
    # jabki Q1/Q.1 "Question 1" banta hai. Quartile/IQR ke paas
    # Q-1 quartile hi hai; operator ke turant baad wala Q-1
    # (x = Q-1) asal ghataav hai, use nahi chhuo. Space wala
    # Q - 1 bhi ghataav hi rehta hai.
    text = re.sub(r"\bquartile\s+Q[-–—]([123])\b",
                  r"quartile \1", text, flags=re.I)
    text = re.sub(r"(\bIQR\b[^.]{0,40})",
                  lambda m: re.sub(r"\bQ[-–—]([123])\b",
                                   r"quartile \1", m.group(1)),
                  text)
    def _q_hyphen_repl(m, _text=text):
        before = _text[:m.start()].rstrip()
        if before and before[-1] in "=+*/<>^%":
            return m.group(0)
        # =/+ jaise chinh is jagah tak "barabar/plus" shabd
        # ban chuke hote hain, isliye woh roop bhi roko.
        if re.search(r"(?:^|\s)(?:return|print|len|barabar|"
                     r"plus|minus|guna|by)$", before):
            return m.group(0)
        return "Question " + m.group(1)
    text = re.sub(r"\bQ[-–—](\d+)\b", _q_hyphen_repl, text)
    text = re.sub(r"\b(\d+(?:st|nd|rd|th))\s*[-–—]\s*"
                  r"(\d+(?:st|nd|rd|th))\b",
                  r"\1 se \2", text, flags=re.I)
    # Chhote akshar wale bindu-sankshipt shabd "w dot r dot t"
    # bante the: w.r.t. x, q.e.d., a.s.a.p., f.y.i., a.k.a.,
    # i.i.d., l.h.s./r.h.s. aur p.a. (neeche wala p.a. niyam
    # dot-niyam ke baad tha, isliye kabhi lagta hi nahi tha).
    # s.t. sirf ganit wale roop mein (s.t. x bada hai 0) such
    # that hai; aam x.y. member/coordinate dot hi rehta hai.
    for _abbr, _word in (
            (r"w\.r\.t", "with respect to"),
            (r"q\.e\.d", "Q E D"),
            (r"a\.s\.a\.p", "as soon as possible"),
            (r"f\.y\.i", "for your information"),
            (r"a\.k\.a", "also known as"),
            (r"d\.i\.y", "D I Y"),
            (r"e\.t\.a", "E T A"),
            (r"r\.s\.v\.p", "R S V P"),
            (r"i\.i\.d", "I I D"),
            (r"l\.h\.s", "L H S"),
            (r"r\.h\.s", "R H S"),
            (r"n\.b", "N B"),
            (r"p\.s", "postscript"),
            (r"p\.a", "per year")):
        text = re.sub(r"\b" + _abbr + r"\.?(?![A-Za-z])", _word,
                      text, flags=re.I)
    text = re.sub(r"\bs\.t\.?(?=\s*[A-Za-z]\s*"
                  r"(?:>=|<=|>|<|bada\b|chhota\b|barabar\b))",
                  "such that", text, flags=re.I)
    text = re.sub(r"\b(?:[A-Z]\.){2,}(?![A-Za-z])",
                  lambda m: " ".join(m.group(0).replace(".", "")),
                  text)
    text = re.sub(r"\betc\.", "vagera", text, flags=re.I)
    text = re.sub(r"\bvs\.", "versus", text, flags=re.I)
    # Padhaate samay akela vs bhi aata hai (vs ka matlab kya hai);
    # ka/ke/ki/matlab se pehle versus bolo, "vs hai" vaise hi rahe.
    text = re.sub(r"\bvs(?=\s+(?:ka|ke|ki|matlab)\b)", "versus",
                  text, flags=re.I)
    text = re.sub(r"\bapprox\.", "lagbhag", text, flags=re.I)
    text = re.sub(r"\bfig\.", "figure", text, flags=re.I)
    # Serial number wale roop Sr./S./Sl. No. pehle pakdo, warna
    # neeche Sr. = Senior ban kar "Senior number 5" banta tha.
    # Bina dot aur chhote akshar wale roop (sr no 5) bhi yahi
    # pakdo; akela S sirf dot ke saath, warna "s no" phansta.
    # w.e.f. aur DOB bhi poore shabdon mein bolo.
    text = re.sub(r"\b(?:Sr|Sl)\.?\s+No\.?(?=\s|$)",
                  "Serial Number", text, flags=re.I)
    text = re.sub(r"\bS\.\s*No\.?(?=\s|$)", "Serial Number", text)
    # D.No. 45 "D dot number 45" banta tha; Door Number bolo.
    text = re.sub(r"\bD\.\s*No\.?(?=\s|$)", "Door Number", text)
    text = re.sub(r"\bw\.e\.f\.", "with effect from", text, flags=re.I)
    text = re.sub(r"\bDOB\b", "date of birth", text)
    # College kagaz wale No. roop poore shabdon mein bolo. Khaas
    # taur par Adm. No. neeche wale Adm. = Admiral niyam mein
    # phans kar "Admiral number" ban jata tha. Bina dot wale
    # roop (Ref No 12, Q No 5) bhi yahi kholo. In jodiyon par
    # ank ki shart nahi — "sr. no. likho"/"mob no do" mein ank
    # na ho tab bhi number hi hai.
    text = re.sub(r"\bRef\.?\s+No\.?(?=\s|$)",
                  "Reference Number", text, flags=re.I)
    text = re.sub(r"\bReg\.?\s+No\.?(?=\s|$)",
                  "Registration Number", text, flags=re.I)
    text = re.sub(r"\bAdm\.?\s+No\.?(?=\s|$)",
                  "Admission Number", text, flags=re.I)
    text = re.sub(r"\bEnroll\.?\s+No\.?(?=\s|$)",
                  "Enrollment Number", text, flags=re.I)
    text = re.sub(r"\bCert\.?\s+No\.?(?=\s|$)",
                  "Certificate Number", text, flags=re.I)
    # Chipka roop Q.No.1/Q.No 1/Q No.1 bhi yahi kholo, warna
    # "Q dot number1" bolta tha. Dot ya space mein se ek
    # zaroor ho, taaki QNote jaisa shabd na phanse.
    text = re.sub(r"\bQ(?:\.\s*|\s+)No\.?\s*(\d)",
                  r"Question Number \1", text, flags=re.I)
    text = re.sub(r"\bQ(?:\.\s*|\s+)No\.?(?=\s|$)",
                  "Question Number", text, flags=re.I)
    # Label ke baad wala Qn dohra bolta tha: Question Q1
    # "Question Question 1", Question number Q1, Sawal Q3
    # "Sawal Question 3", prashn Q4, Q.No. Q1 "Question
    # Number Question 1", Question Q1-Q5 bhi. Label pehle
    # se likha hai to sirf ank bolo. "The question is Q1"
    # mein beech mein "is" hai, nahi phansta; Chapter Q1
    # aur labels wali list vaise hi rehti hai.
    text = re.sub(
        r"\b(Question|question|Sawal|sawal|Prashna|prashna|"
        r"Prashn|prashn)(\s+(?i:number|no\.?))?\s+"
        r"(?:Question\s+|Q\.?\s*)(\d+)",
        lambda m: m.group(1) + (m.group(2) or "") + " "
        + m.group(3), text)
    # Range ke baad likha tak dohra bolta tha: Q1..Q5 tak
    # "Question 1 se Question 5 tak tak", 1..10 tak bhi.
    # Sirf ank ke baad wala tak tak ek karo, aam "ghar tak
    # tak gaya" nahi phansta.
    text = re.sub(r"(\d\s+)tak tak\b", r"\1tak", text)
    text = re.sub(r"\bPh\.?\s+No\.?(?=\s|$)", "Phone Number", text,
                  flags=re.I)
    text = re.sub(r"\bMob\.?\s+No\.?(?=\s|$)", "Mobile Number", text,
                  flags=re.I)
    # H. No. House Number hai; neeche wala purana niyam No. ke
    # number banne se haar jata tha, isliye yahi pehle pakdo.
    text = re.sub(r"\bH\.?\s+No\.?(?=\s*\d)", "House Number", text)
    # Bina dot wala bada No ank se pehle number hai (No 5 wala,
    # roll No 21); chhota no aur bina ank wala No nahi phansta.
    text = re.sub(r"\bNo(?=\s+\d)", "number", text)
    # Jagah/cheez ke naam ke baad bina dot wala chhota no bhi
    # number hai (Room no 101, roll no 21, Bus no 5, Seat
    # no: 12, Flat no-4, Room no101); akela chhota no (no 5
    # students) aur Room note 5 jaise shabd nahi phanste.
    # Plural nos bhi yahi kholo (Room nos 5 aur 6).
    _no_nouns = (
        r"room|roll|seat|bus|train|flat|house|shop|gate|"
        r"platform|ward|bed|counter|window|table|coach|"
        r"berth|ticket|order|invoice|bill|form|application|"
        r"registration|enrollment|admission|hall|block|"
        r"building|plot|vehicle|car|bike|flight|account|"
        r"phone|mobile|serial|page|question|chapter|unit|"
        r"section|part|group|batch|class|lab|hostel|floor|"
        r"wing|lane|survey|khasra|card|certificate|licence|"
        r"license|passport|policy|loan|cheque|receipt|"
        r"voucher|entry|door|locker|cabin|desk|bench|row|"
        r"column|line|item|model|channel|episode|volume|"
        r"issue|edition|copy|set|paper|exam|test|assignment|"
        r"lecture|slot|shift|route|stop|station|branch|"
        r"office|department|division|zone|sector|phase|"
        r"level|grade|rank|kamra|ghar|dukan|makan|gali")
    text = re.sub(r"\b(" + _no_nouns + r")\s+nos\.?\s*[:\-]?\s*"
                  r"(?=\d)", r"\1 numbers ", text, flags=re.I)
    text = re.sub(r"\b(" + _no_nouns + r")\s+no\.?\s*[:\-]?\s*"
                  r"(?=\d)", r"\1 number ", text, flags=re.I)
    # Bazaar wale naap: 500 gm/gms grams, 1 gm gram, 2 doz
    # dozen. Ank se pehle wala GM (General Manager) aur bina
    # ank wala gm/doz nahi phansta.
    text = re.sub(r"\b1\s*gms?\b", "1 gram", text, flags=re.I)
    text = re.sub(r"(\d)\s*gms?\b", r"\1 grams", text, flags=re.I)
    text = re.sub(r"(\d)\s*doz\.?\b", r"\1 dozen", text,
                  flags=re.I)
    # 24x7 "24 by 7" bolta tha, jabki 24/7 chaubees saat hai;
    # dono ek jaise bolo. 24*7 / 24×7 upar guna ban chuke hote
    # hain, isliye unka bana roop bhi yahin theek karo (aam
    # 24 guna 7 wala ganit sandarbh nahi phansta kyunki woh
    # "24 guna 7 = 168" barabar ke saath aata hai).
    text = re.sub(r"\b24\s*x\s*7\b(?!\s*(?:=|barabar))", "chaubees saat", text,
                  flags=re.I)
    text = re.sub(r"\b24\s*×\s*7\b(?!\s*(?:=|barabar))", "chaubees saat", text)
    text = re.sub(r"\b24\s+guna\s+7\b(?!\s*(?:=|barabar))",
                  "chaubees saat", text, flags=re.I)
    # Naap wala ank-x-ank "by" bolta hai, guna nahi:
    # resolution 1920x1080, 2x3 matrix, room 10x12 feet.
    # Sandarbh shabd pehle/baad mein ho ya dono ank bade hon
    # tabhi by; barabar wala ganit (2 x 3 = 6) aur scientific
    # (6.02 x 10^23) guna hi rahe.
    _dim_src = text

    def _dim_repl(m):
        _pre = _dim_src[max(0, m.start() - 50):m.start()]
        _post = _dim_src[m.end():m.end() + 30]
        if re.match(r"\s*(?:=|barabar|\^)", _post, re.I):
            return m.group(0)
        _ctx = (r"resolution|screen|photo|image|picture|"
                r"matrix|grid|board|size|room|kamra|display|"
                r"video|paper|sheet|plot|land|tasveer|"
                r"dimension|naap")
        _unit = (r"pixels?|px|feet|foot|ft|inch|inches|cm|"
                 r"mm|metres?|meters?|matrix|grid|board|"
                 r"chess|photo|screen")
        if (re.search(r"\b(?:" + _ctx + r")\b[^.]{0,40}$",
                      _pre, re.I)
                or re.match(r"\s*(?:" + _unit + r")\b",
                            _post, re.I)
                or (int(m.group(1)) >= 100
                    and int(m.group(2)) >= 100)):
            return m.group(1) + " by " + m.group(2)
        return m.group(0)

    text = re.sub(r"(\d+)\s*x\s*(\d+)", _dim_repl, text,
                  flags=re.I)
    # Ank-x-ank guna hai (5x5 matrix); 24x7 upar pehle pakda
    # gaya. Ank ke baad akela x sirf zyada/speed/zoom jaise
    # sandarbh mein guna, warna 3x + 2 wala algebra bachta hai.
    text = re.sub(r"(\d)\s*x\s*(\d)", r"\1 guna \2", text,
                  flags=re.I)
    text = re.sub(r"(\d+(?:\.\d+)?)x(?=\s+(?:zyada|speed|zoom|"
                  r"fast|bada|chhota)\b)", r"\1 guna", text,
                  flags=re.I)
    # College kagaz/notice wale bache sankshipt shabd poore bolo:
    # Encl. enclosure, P.T.O. please turn over, contd. continued,
    # prac. practical, syll. syllabus, wt. weight, dist./teh./
    # vill. district/tehsil/village. Ank ke baad mo./wk. months/
    # weeks (1 mo./1 wk. singular), per cent percent, first/
    # second/third div. division, LHS/RHS akshar-akshar.
    text = re.sub(r"\bEncl\.", "enclosure", text, flags=re.I)
    text = re.sub(r"\bP\.T\.O\.", "please turn over", text, flags=re.I)
    text = re.sub(r"\bcontd\.", "continued", text, flags=re.I)
    text = re.sub(r"\bprac\.", "practical", text, flags=re.I)
    text = re.sub(r"\bsyll\.", "syllabus", text, flags=re.I)
    text = re.sub(r"\bwt\.", "weight", text, flags=re.I)
    # dist. function mein distribution hai, district nahi.
    # Ank se pehle dist. distance hai (dist. 10 km), naam se
    # pehle district (dist. Jaunpur).
    text = re.sub(r"\bdist\.(?=\s+function)", "distribution", text,
                  flags=re.I)
    text = re.sub(r"\bdist\.(?=\s*\d)", "distance", text,
                  flags=re.I)
    text = re.sub(r"\bdist\.", "district", text, flags=re.I)
    # sol. solution hai (bina dot wala sol aise hi rahe); pop.
    # sirf of/ank/badh-ghat sandarbh mein population, pop.
    # music nahi phansta.
    text = re.sub(r"\bsol\.", "solution", text, flags=re.I)
    text = re.sub(r"\bpop\.(?=\s+(?:of|badh|ghat|kul|total)\b|"
                  r"\s*\d)", "population", text, flags=re.I)
    text = re.sub(r"\bteh\.", "tehsil", text, flags=re.I)
    text = re.sub(r"\bvill\.", "village", text, flags=re.I)
    text = re.sub(r"\b1\s*mo\.", "1 month", text, flags=re.I)
    text = re.sub(r"(\d)\s*mo\.", r"\1 months", text, flags=re.I)
    text = re.sub(r"\b1\s*wk\.", "1 week", text, flags=re.I)
    text = re.sub(r"(\d)\s*wk\.", r"\1 weeks", text, flags=re.I)
    text = re.sub(r"\bper\s+cent\b", "percent", text, flags=re.I)
    text = re.sub(r"\b(first|second|third)\s+div\.",
                  r"\1 division", text, flags=re.I)
    text = re.sub(r"\bLHS\b", "L H S", text)
    text = re.sub(r"\bRHS\b", "R H S", text)
    # Notes ke bache sankshipt shabd bhi poore bolo: para./ques.
    # ank se pehle, asst./assoc. professor se pehle, inst./coll.,
    # aur figs./refs./exs. jaise bahuvachan roop. Naam se pehle
    # Prof./Kum./Mohd./Md. bhi poore shabdon mein bolo.
    text = re.sub(r"\bparas\.?(?=\s*\d)", "paragraphs", text, flags=re.I)
    text = re.sub(r"\bpara\.(?=\s*\d)", "paragraph", text, flags=re.I)
    text = re.sub(r"\b(?:ques|quest)\.(?=\s*\d)", "question", text,
                  flags=re.I)
    text = re.sub(r"\basst\.(?=\s*prof)", "assistant", text, flags=re.I)
    text = re.sub(r"\bassoc\.(?=\s*prof)", "associate", text, flags=re.I)
    text = re.sub(r"\binst\.", "institute", text, flags=re.I)
    text = re.sub(r"\bcoll\.", "college", text, flags=re.I)
    for abbr, word in (("figs", "figures"), ("refs", "references"),
                       ("exs", "examples"), ("probs", "problems"),
                       ("sols", "solutions"), ("tbls", "tables"),
                       ("chs", "chapters"), ("pgs", "pages")):
        text = re.sub(r"\b" + abbr + r"\.(?=\s*\d)", word, text,
                      flags=re.I)
    text = re.sub(r"\bProf\.(?=\s*[A-Z])", "Professor", text)
    text = re.sub(r"\bprof\.(?=\s*[A-Z])", "professor", text)
    text = re.sub(r"\bKum\.(?=\s*[A-Z])", "Kumari", text)
    text = re.sub(r"\bMohd\.(?=\s*[A-Z])", "Mohammad", text)
    text = re.sub(r"\bMd\.(?=\s*[A-Z])", "Mohammad", text)
    # Kanoon/notes ke bahuvachan aur bache sankshipt shabd poore
    # bolo: secs./arts./cls. ank se pehle, cl. clause, appx.
    # appendix, annex. annexure, sch. schedule, notif.
    # notification, dt./dtd. dated, op. cit./loc. cit. wahi
    # source, eqn./eqns. equation(s), std. dev. standard
    # deviation, freq. frequency. Slash wale AM/PM, maxima/
    # minima aur AR/VR ko "by" mat bolo.
    for abbr, word in (("secs", "sections"), ("arts", "articles"),
                       ("cls", "clauses"), ("eqns", "equations")):
        text = re.sub(r"\b" + abbr + r"\.(?=\s*\d)", word, text,
                      flags=re.I)
    text = re.sub(r"\bcl\.(?=\s*\d)", "clause", text, flags=re.I)
    text = re.sub(r"\beqn\.(?=\s*\d)", "equation", text, flags=re.I)
    text = re.sub(r"\bappx\.", "appendix", text, flags=re.I)
    text = re.sub(r"\bannex\.(?=\s*[\dA-Z])", "annexure", text,
                  flags=re.I)
    text = re.sub(r"\bsch\.(?=\s*\d)", "schedule", text, flags=re.I)
    text = re.sub(r"\bnotif\.", "notification", text, flags=re.I)
    text = re.sub(r"\b(?:dt|dtd)\.(?=\s*\d)", "dated", text,
                  flags=re.I)
    text = re.sub(r"\bop\.\s*cit\.", "wahi source", text, flags=re.I)
    text = re.sub(r"\bloc\.\s*cit\.", "wahi jagah", text, flags=re.I)
    text = re.sub(r"\bstd\.\s*dev\.", "standard deviation", text,
                  flags=re.I)
    text = re.sub(r"\bfreq\.", "frequency", text, flags=re.I)
    text = re.sub(r"\bAM\s*/\s*PM\b", "A M or P M", text)
    text = re.sub(r"\bmaxima\s*/\s*minima\b", "maxima or minima",
                  text, flags=re.I)
    text = re.sub(r"\bAR\s*/\s*VR\b", "A R V R", text)
    # Notes/kagaz ke aur bache sankshipt shabd poore bolo: prop.
    # ank se pehle proposition, eds. editors, trans. by translated
    # by, rev. edition revised edition, ank ke baad hrs./mins.
    # hours/minutes (1 singular), sq./cu. ikai se pehle square/
    # cubic, diam. diameter, intro. introduction, misc.
    # miscellaneous, bal. balance, adv. payment advance payment,
    # obs. ank se pehle observation, lab. laboratory, pract.
    # practical, abbr. abbreviation, info. information.
    text = re.sub(r"\bprop\.(?=\s*\d)", "proposition", text,
                  flags=re.I)
    text = re.sub(r"\beds\.", "editors", text, flags=re.I)
    text = re.sub(r"\btrans\.(?=\s+by\b)", "translated", text,
                  flags=re.I)
    text = re.sub(r"\brev\.(?=\s+(?:ed\.|edition)\b)", "revised",
                  text, flags=re.I)
    text = re.sub(r"\b1\s*(?:hr|hrs)\.", "1 hour", text, flags=re.I)
    text = re.sub(r"(\d)\s*(?:hr|hrs)\.", r"\1 hours", text,
                  flags=re.I)
    text = re.sub(r"\b1\s*(?:min|mins)\.", "1 minute", text,
                  flags=re.I)
    text = re.sub(r"(\d)\s*mins\.", r"\1 minutes", text, flags=re.I)
    for unit, word in (("km", "kilometres"), ("m", "metres"),
                       ("cm", "centimetres"), ("ft", "feet")):
        text = re.sub(r"\bsq\.\s*" + unit + r"\.?(?!\w)",
                      "square " + word, text, flags=re.I)
        text = re.sub(r"\bcu\.\s*" + unit + r"\.?(?!\w)",
                      "cubic " + word, text, flags=re.I)
    text = re.sub(r"\bdiam\.", "diameter", text, flags=re.I)
    text = re.sub(r"\bintro\.", "introduction", text, flags=re.I)
    text = re.sub(r"\bmisc\.", "miscellaneous", text, flags=re.I)
    text = re.sub(r"\bbal\.", "balance", text, flags=re.I)
    text = re.sub(r"\badv\.(?=\s+(?:payment|fees?)\b)", "advance",
                  text, flags=re.I)
    text = re.sub(r"\bobs\.(?=\s*\d)", "observation", text,
                  flags=re.I)
    text = re.sub(r"\blab\.", "laboratory", text, flags=re.I)
    text = re.sub(r"\bpract\.", "practical", text, flags=re.I)
    text = re.sub(r"\babbr\.", "abbreviation", text, flags=re.I)
    text = re.sub(r"\binfo\.", "information", text, flags=re.I)
    # Notes/lab ke aur bache sankshipt shabd poore bolo: coroll.
    # ank se pehle corollary, coeff. coefficient, org.
    # organization, est. saal se pehle established, hyp. test se
    # pehle hypothesis, param. parameter, addr. address, exp.
    # ank se pehle experiment.
    text = re.sub(r"\bcoroll\.(?=\s*\d)", "corollary", text,
                  flags=re.I)
    text = re.sub(r"\bcoeff\.", "coefficient", text, flags=re.I)
    text = re.sub(r"\borg\.", "organization", text, flags=re.I)
    text = re.sub(r"\best\.(?=\s*\d{4}\b)", "established", text,
                  flags=re.I)
    text = re.sub(r"\bhyp\.(?=\s+(?:test|statement)\b)",
                  "hypothesis", text, flags=re.I)
    text = re.sub(r"\bparam\.", "parameter", text, flags=re.I)
    text = re.sub(r"\baddr\.", "address", text, flags=re.I)
    text = re.sub(r"\bexp\.(?=\s*\d)", "experiment", text,
                  flags=re.I)
    # Campus/notice ke aur bache sankshipt shabd poore bolo: lib.
    # library, bldg. building, blk. ank/akshar se pehle block,
    # subj. subject, mgmt. management, acad. academic, sched.
    # schedule, recd. received, reqd. required, mfg.
    # manufacturing, opp. opposite, extn. extension, mob. ank se
    # pehle mobile.
    # B.Lib./M.Lib. degree hai, library nahi — use chhodo,
    # degree wala niyam neeche use "B Lib" bolega.
    text = re.sub(r"(?<![BM]\.)\blib\.", "library", text,
                  flags=re.I)
    text = re.sub(r"\bbldg\.", "building", text, flags=re.I)
    text = re.sub(r"\bblk\.(?=\s*[\dA-Z])", "block", text,
                  flags=re.I)
    text = re.sub(r"\bsubj\.", "subject", text, flags=re.I)
    text = re.sub(r"\bmgmt\.", "management", text, flags=re.I)
    text = re.sub(r"\bacad\.", "academic", text, flags=re.I)
    text = re.sub(r"\bsched\.", "schedule", text, flags=re.I)
    text = re.sub(r"\brecd\.", "received", text, flags=re.I)
    text = re.sub(r"\breqd\.", "required", text, flags=re.I)
    text = re.sub(r"\bmfg\.", "manufacturing", text, flags=re.I)
    text = re.sub(r"\bopp\.", "opposite", text, flags=re.I)
    text = re.sub(r"\bextn\.", "extension", text, flags=re.I)
    text = re.sub(r"\bmob\.(?=\s*\d)", "mobile", text, flags=re.I)
    # Notice/form ke aur sankshipt shabd: incl. including, excl.
    # excluding, avail. available, appln. application, attd.
    # attendance, admn. admission, regd. registered, secy.
    # secretary, supdt. superintendent, addl. additional, dy.
    # deputy, jt. joint.
    text = re.sub(r"\bincl\.", "including", text, flags=re.I)
    text = re.sub(r"\bexcl\.", "excluding", text, flags=re.I)
    text = re.sub(r"\bavail\.", "available", text, flags=re.I)
    text = re.sub(r"\bappln\.", "application", text, flags=re.I)
    text = re.sub(r"\battd\.", "attendance", text, flags=re.I)
    text = re.sub(r"\badmn\.", "admission", text, flags=re.I)
    text = re.sub(r"\bregd\.", "registered", text, flags=re.I)
    text = re.sub(r"\bsecy\.", "secretary", text, flags=re.I)
    text = re.sub(r"\bsupdt\.", "superintendent", text, flags=re.I)
    text = re.sub(r"\baddl\.", "additional", text, flags=re.I)
    text = re.sub(r"\bdy\.", "deputy", text, flags=re.I)
    text = re.sub(r"\bjt\.", "joint", text, flags=re.I)
    # College notice ke aur sankshipt shabd: apprx. approximately,
    # nos. ank se pehle numbers, certif. certificate, deptt.
    # department, affil. affiliated, recogd. recognized, examn.
    # examination, evaln. evaluation, verificn. verification,
    # registrn. registration.
    text = re.sub(r"\bapprx\.", "approximately", text, flags=re.I)
    text = re.sub(r"\bnos\.(?=\s*\d)", "numbers", text, flags=re.I)
    text = re.sub(r"\bcertif\.", "certificate", text, flags=re.I)
    text = re.sub(r"\bdeptt\.", "department", text, flags=re.I)
    text = re.sub(r"\baffil\.", "affiliated", text, flags=re.I)
    text = re.sub(r"\brecogd\.", "recognized", text, flags=re.I)
    text = re.sub(r"\bexamn\.", "examination", text, flags=re.I)
    text = re.sub(r"\bevaln\.", "evaluation", text, flags=re.I)
    text = re.sub(r"\bverificn\.", "verification", text, flags=re.I)
    text = re.sub(r"\bregistrn\.", "registration", text, flags=re.I)
    # Notice ke aur sankshipt shabd: instt. institute, admissn.
    # admission, enrolmt. enrollment, notifn. notification,
    # circulr. circular, ordinanc. ordinance, reguln. regulation,
    # affiliatn. affiliation, recognitn. recognition, examinatn.
    # examination.
    text = re.sub(r"\binstt\.", "institute", text, flags=re.I)
    text = re.sub(r"\badmissn\.", "admission", text, flags=re.I)
    text = re.sub(r"\benrolmt\.", "enrollment", text, flags=re.I)
    text = re.sub(r"\bnotifn\.", "notification", text, flags=re.I)
    text = re.sub(r"\bcirculr\.", "circular", text, flags=re.I)
    text = re.sub(r"\bordinanc\.", "ordinance", text, flags=re.I)
    text = re.sub(r"\breguln\.", "regulation", text, flags=re.I)
    text = re.sub(r"\baffiliatn\.", "affiliation", text, flags=re.I)
    text = re.sub(r"\brecognitn\.", "recognition", text, flags=re.I)
    text = re.sub(r"\bexaminatn\.", "examination", text, flags=re.I)
    # Notice ke aur sankshipt shabd: assn. association, distt.
    # district, estd. established, educn. education, instructn.
    # instruction, fellowshp. fellowship, sanctiond. sanctioned,
    # dispatchd. dispatched, forwardd. forwarded, submittd.
    # submitted.
    text = re.sub(r"\bassn\.", "association", text, flags=re.I)
    text = re.sub(r"\bdistt\.", "district", text, flags=re.I)
    text = re.sub(r"\bestd\.", "established", text, flags=re.I)
    text = re.sub(r"\beducn\.", "education", text, flags=re.I)
    text = re.sub(r"\binstructn\.", "instruction", text, flags=re.I)
    text = re.sub(r"\bfellowshp\.", "fellowship", text, flags=re.I)
    text = re.sub(r"\bsanctiond\.", "sanctioned", text, flags=re.I)
    text = re.sub(r"\bdispatchd\.", "dispatched", text, flags=re.I)
    text = re.sub(r"\bforwardd\.", "forwarded", text, flags=re.I)
    text = re.sub(r"\bsubmittd\.", "submitted", text, flags=re.I)
    # Notice ke aur sankshipt shabd: principl. principal, librarn.
    # librarian, scholarshp. scholarship, examinr. examiner,
    # invigilatr. invigilator, moderatr. moderator, evaluatr.
    # evaluator, coordinatr. coordinator, directr. director,
    # registrr. registrar.
    text = re.sub(r"\bprincipl\.", "principal", text, flags=re.I)
    text = re.sub(r"\blibrarn\.", "librarian", text, flags=re.I)
    text = re.sub(r"\bscholarshp\.", "scholarship", text, flags=re.I)
    text = re.sub(r"\bexaminr\.", "examiner", text, flags=re.I)
    text = re.sub(r"\binvigilatr\.", "invigilator", text, flags=re.I)
    text = re.sub(r"\bmoderatr\.", "moderator", text, flags=re.I)
    text = re.sub(r"\bevaluatr\.", "evaluator", text, flags=re.I)
    text = re.sub(r"\bcoordinatr\.", "coordinator", text, flags=re.I)
    text = re.sub(r"\bdirectr\.", "director", text, flags=re.I)
    text = re.sub(r"\bregistrr\.", "registrar", text, flags=re.I)
    # Notice ke aur sankshipt shabd: chancellr. chancellor,
    # treasurr. treasurer, controllr. controller, inspectr.
    # inspector, supervisr. supervisor, instructr. instructor,
    # lecturr. lecturer, counsellr. counsellor, wardn. warden,
    # proctr. proctor.
    text = re.sub(r"\bchancellr\.", "chancellor", text, flags=re.I)
    text = re.sub(r"\btreasurr\.", "treasurer", text, flags=re.I)
    text = re.sub(r"\bcontrollr\.", "controller", text, flags=re.I)
    text = re.sub(r"\binspectr\.", "inspector", text, flags=re.I)
    text = re.sub(r"\bsupervisr\.", "supervisor", text, flags=re.I)
    text = re.sub(r"\binstructr\.", "instructor", text, flags=re.I)
    text = re.sub(r"\blecturr\.", "lecturer", text, flags=re.I)
    text = re.sub(r"\bcounsellr\.", "counsellor", text, flags=re.I)
    text = re.sub(r"\bwardn\.", "warden", text, flags=re.I)
    text = re.sub(r"\bproctr\.", "proctor", text, flags=re.I)
    # Notice ke aur sankshipt shabd: faclty. faculty, teachr.
    # teacher, profsr. professor, studnt. student, reserchr.
    # researcher, mentr. mentor, tutr. tutor, trainr. trainer,
    # observr. observer, reportr. reporter.
    text = re.sub(r"\bfaclty\.", "faculty", text, flags=re.I)
    text = re.sub(r"\bteachr\.", "teacher", text, flags=re.I)
    text = re.sub(r"\bprofsr\.", "professor", text, flags=re.I)
    text = re.sub(r"\bstudnt\.", "student", text, flags=re.I)
    text = re.sub(r"\breserchr\.", "researcher", text, flags=re.I)
    text = re.sub(r"\bmentr\.", "mentor", text, flags=re.I)
    text = re.sub(r"\btutr\.", "tutor", text, flags=re.I)
    text = re.sub(r"\btrainr\.", "trainer", text, flags=re.I)
    text = re.sub(r"\bobservr\.", "observer", text, flags=re.I)
    text = re.sub(r"\breportr\.", "reporter", text, flags=re.I)
    # Notice ke aur sankshipt shabd: candidt. candidate, applicnt.
    # applicant, scholr. scholar, hostl. hostel, classrm. classroom,
    # laboratry. laboratory, seminr. seminar, lectre. lecture,
    # assignmt. assignment, presentatn. presentation.
    text = re.sub(r"\bcandidt\.", "candidate", text, flags=re.I)
    text = re.sub(r"\bapplicnt\.", "applicant", text, flags=re.I)
    text = re.sub(r"\bscholr\.", "scholar", text, flags=re.I)
    text = re.sub(r"\bhostl\.", "hostel", text, flags=re.I)
    text = re.sub(r"\bclassrm\.", "classroom", text, flags=re.I)
    text = re.sub(r"\blaboratry\.", "laboratory", text, flags=re.I)
    text = re.sub(r"\bseminr\.", "seminar", text, flags=re.I)
    text = re.sub(r"\blectre\.", "lecture", text, flags=re.I)
    text = re.sub(r"\bassignmt\.", "assignment", text, flags=re.I)
    text = re.sub(r"\bpresentatn\.", "presentation", text, flags=re.I)
    # Notice ke aur sankshipt shabd: curriculm. curriculum, timetabl.
    # timetable, workshp. workshop, tutrial. tutorial, practicl.
    # practical, theortical. theoretical, semestr. semester, calendr.
    # calendar, syllabs. syllabus, academc. academic.
    text = re.sub(r"\bcurriculm\.", "curriculum", text, flags=re.I)
    text = re.sub(r"\btimetabl\.", "timetable", text, flags=re.I)
    text = re.sub(r"\bworkshp\.", "workshop", text, flags=re.I)
    text = re.sub(r"\btutrial\.", "tutorial", text, flags=re.I)
    text = re.sub(r"\bpracticl\.", "practical", text, flags=re.I)
    text = re.sub(r"\btheortical\.", "theoretical", text, flags=re.I)
    text = re.sub(r"\bsemestr\.", "semester", text, flags=re.I)
    text = re.sub(r"\bcalendr\.", "calendar", text, flags=re.I)
    text = re.sub(r"\bsyllabs\.", "syllabus", text, flags=re.I)
    text = re.sub(r"\bacademc\.", "academic", text, flags=re.I)
    # Notice ke aur sankshipt shabd: attendnce. attendance,
    # announcemnt. announcement, orientatn. orientation, inductn.
    # induction, convocatn. convocation, graduatn. graduation,
    # placemnt. placement, internshp. internship, dissertatn.
    # dissertation, registratn. registration.
    text = re.sub(r"\battendnce\.", "attendance", text, flags=re.I)
    text = re.sub(r"\bannouncemnt\.", "announcement", text, flags=re.I)
    text = re.sub(r"\borientatn\.", "orientation", text, flags=re.I)
    text = re.sub(r"\binductn\.", "induction", text, flags=re.I)
    text = re.sub(r"\bconvocatn\.", "convocation", text, flags=re.I)
    text = re.sub(r"\bgraduatn\.", "graduation", text, flags=re.I)
    text = re.sub(r"\bplacemnt\.", "placement", text, flags=re.I)
    text = re.sub(r"\binternshp\.", "internship", text, flags=re.I)
    text = re.sub(r"\bdissertatn\.", "dissertation", text, flags=re.I)
    text = re.sub(r"\bregistratn\.", "registration", text, flags=re.I)
    # Notice ke aur sankshipt shabd: assessmnt. assessment,
    # evaluatn. evaluation, submissn. submission, eligiblty.
    # eligibility, applicatn. application, documentatn.
    # documentation, participatn. participation, collaboratn.
    # collaboration, innovatn. innovation, reserch. research.
    text = re.sub(r"\bassessmnt\.", "assessment", text, flags=re.I)
    text = re.sub(r"\bevaluatn\.", "evaluation", text, flags=re.I)
    text = re.sub(r"\bsubmissn\.", "submission", text, flags=re.I)
    text = re.sub(r"\beligiblty\.", "eligibility", text, flags=re.I)
    text = re.sub(r"\bapplicatn\.", "application", text, flags=re.I)
    text = re.sub(r"\bdocumentatn\.", "documentation", text, flags=re.I)
    text = re.sub(r"\bparticipatn\.", "participation", text, flags=re.I)
    text = re.sub(r"\bcollaboratn\.", "collaboration", text, flags=re.I)
    text = re.sub(r"\binnovatn\.", "innovation", text, flags=re.I)
    text = re.sub(r"\breserch\.", "research", text, flags=re.I)
    # Notice ke aur sankshipt shabd: developmnt. development,
    # managemnt. management, achievemnt. achievement, performnce.
    # performance, guidnce. guidance, assistnce. assistance,
    # maintennce. maintenance, governmnt. government, environmnt.
    # environment, improvemnt. improvement.
    text = re.sub(r"\bdevelopmnt\.", "development", text, flags=re.I)
    text = re.sub(r"\bmanagemnt\.", "management", text, flags=re.I)
    text = re.sub(r"\bachievemnt\.", "achievement", text, flags=re.I)
    text = re.sub(r"\bperformnce\.", "performance", text, flags=re.I)
    text = re.sub(r"\bguidnce\.", "guidance", text, flags=re.I)
    text = re.sub(r"\bassistnce\.", "assistance", text, flags=re.I)
    text = re.sub(r"\bmaintennce\.", "maintenance", text, flags=re.I)
    text = re.sub(r"\bgovernmnt\.", "government", text, flags=re.I)
    text = re.sub(r"\benvironmnt\.", "environment", text, flags=re.I)
    text = re.sub(r"\bimprovemnt\.", "improvement", text, flags=re.I)
    # Notice ke aur sankshipt shabd: employmnt. employment,
    # recruitmnt. recruitment, opportunty. opportunity, qualificatn.
    # qualification, responsibilty. responsibility, requiremnt.
    # requirement, infrastructre. infrastructure, entrepreneurshp.
    # entrepreneurship, professionl. professional, organizatn.
    # organization.
    text = re.sub(r"\bemploymnt\.", "employment", text, flags=re.I)
    text = re.sub(r"\brecruitmnt\.", "recruitment", text, flags=re.I)
    text = re.sub(r"\bopportunty\.", "opportunity", text, flags=re.I)
    text = re.sub(r"\bqualificatn\.", "qualification", text, flags=re.I)
    text = re.sub(r"\bresponsibilty\.", "responsibility", text, flags=re.I)
    text = re.sub(r"\brequiremnt\.", "requirement", text, flags=re.I)
    text = re.sub(r"\binfrastructre\.", "infrastructure", text, flags=re.I)
    text = re.sub(r"\bentrepreneurshp\.", "entrepreneurship", text, flags=re.I)
    text = re.sub(r"\bprofessionl\.", "professional", text, flags=re.I)
    text = re.sub(r"\borganizatn\.", "organization", text, flags=re.I)
    # Computer vishay ke sankshipt shabd: computr. computer,
    # softwre. software, hardwre. hardware, databse. database,
    # netwrk. network, programng. programming, algorthm. algorithm,
    # technolgy. technology, informtn. information, communictn.
    # communication.
    text = re.sub(r"\bcomputr\.", "computer", text, flags=re.I)
    text = re.sub(r"\bsoftwre\.", "software", text, flags=re.I)
    text = re.sub(r"\bhardwre\.", "hardware", text, flags=re.I)
    text = re.sub(r"\bdatabse\.", "database", text, flags=re.I)
    text = re.sub(r"\bnetwrk\.", "network", text, flags=re.I)
    text = re.sub(r"\bprogramng\.", "programming", text, flags=re.I)
    text = re.sub(r"\balgorthm\.", "algorithm", text, flags=re.I)
    text = re.sub(r"\btechnolgy\.", "technology", text, flags=re.I)
    text = re.sub(r"\binformtn\.", "information", text, flags=re.I)
    text = re.sub(r"\bcommunictn\.", "communication", text, flags=re.I)
    # Science/maths vishay ke sankshipt shabd: calclus. calculus,
    # geometr. geometry, trigonomtry. trigonometry, statstcs.
    # statistics, probablty. probability, equatn. equation,
    # derivatn. derivation, hypothess. hypothesis, experimnt.
    # experiment, observatn. observation.
    text = re.sub(r"\bcalclus\.", "calculus", text, flags=re.I)
    text = re.sub(r"\bgeometr\.", "geometry", text, flags=re.I)
    text = re.sub(r"\btrigonomtry\.", "trigonometry", text, flags=re.I)
    text = re.sub(r"\bstatstcs\.", "statistics", text, flags=re.I)
    text = re.sub(r"\bprobablty\.", "probability", text, flags=re.I)
    text = re.sub(r"\bequatn\.", "equation", text, flags=re.I)
    text = re.sub(r"\bderivatn\.", "derivation", text, flags=re.I)
    text = re.sub(r"\bhypothess\.", "hypothesis", text, flags=re.I)
    text = re.sub(r"\bexperimnt\.", "experiment", text, flags=re.I)
    text = re.sub(r"\bobservatn\.", "observation", text, flags=re.I)
    # Science vishay ke sankshipt shabd: physcs. physics,
    # chemstry. chemistry, biolgy. biology, botan. botany,
    # zoolgy. zoology, astronmy. astronomy, geolgy. geology,
    # psycholgy. psychology, sociolgy. sociology, philosphy. philosophy.
    text = re.sub(r"\bphyscs\.", "physics", text, flags=re.I)
    text = re.sub(r"\bchemstry\.", "chemistry", text, flags=re.I)
    text = re.sub(r"\bbiolgy\.", "biology", text, flags=re.I)
    text = re.sub(r"\bbotan\.", "botany", text, flags=re.I)
    text = re.sub(r"\bzoolgy\.", "zoology", text, flags=re.I)
    text = re.sub(r"\bastronmy\.", "astronomy", text, flags=re.I)
    text = re.sub(r"\bgeolgy\.", "geology", text, flags=re.I)
    text = re.sub(r"\bpsycholgy\.", "psychology", text, flags=re.I)
    text = re.sub(r"\bsociolgy\.", "sociology", text, flags=re.I)
    text = re.sub(r"\bphilosphy\.", "philosophy", text, flags=re.I)
    # Humanities/commerce vishay ke sankshipt shabd: histry. history,
    # geogrphy. geography, economcs. economics, accntng. accounting,
    # marketng. marketing, litratre. literature, lingustcs.
    # linguistics, anthroplgy. anthropology, archaeolgy. archaeology,
    # biotechnolgy. biotechnology.
    text = re.sub(r"\bhistry\.", "history", text, flags=re.I)
    text = re.sub(r"\bgeogrphy\.", "geography", text, flags=re.I)
    text = re.sub(r"\beconomcs\.", "economics", text, flags=re.I)
    text = re.sub(r"\baccntng\.", "accounting", text, flags=re.I)
    text = re.sub(r"\bmarketng\.", "marketing", text, flags=re.I)
    text = re.sub(r"\blitratre\.", "literature", text, flags=re.I)
    text = re.sub(r"\blingustcs\.", "linguistics", text, flags=re.I)
    text = re.sub(r"\banthroplgy\.", "anthropology", text, flags=re.I)
    text = re.sub(r"\barchaeolgy\.", "archaeology", text, flags=re.I)
    text = re.sub(r"\bbiotechnolgy\.", "biotechnology", text, flags=re.I)
    # Engineering vishay ke sankshipt shabd: mechancl. mechanical,
    # electrcl. electrical, electrncs. electronics, thermodynamcs.
    # thermodynamics, structrl. structural, robotcs. robotics,
    # aerospce. aerospace, chemcal. chemical, environmntl.
    # environmental, manufacturng. manufacturing.
    text = re.sub(r"\bmechancl\.", "mechanical", text, flags=re.I)
    text = re.sub(r"\belectrcl\.", "electrical", text, flags=re.I)
    text = re.sub(r"\belectrncs\.", "electronics", text, flags=re.I)
    text = re.sub(r"\bthermodynamcs\.", "thermodynamics", text, flags=re.I)
    text = re.sub(r"\bstructrl\.", "structural", text, flags=re.I)
    text = re.sub(r"\brobotcs\.", "robotics", text, flags=re.I)
    text = re.sub(r"\baerospce\.", "aerospace", text, flags=re.I)
    text = re.sub(r"\bchemcal\.", "chemical", text, flags=re.I)
    text = re.sub(r"\benvironmntl\.", "environmental", text, flags=re.I)
    text = re.sub(r"\bmanufacturng\.", "manufacturing", text, flags=re.I)
    # Aur engineering vishay: civl. civil, automoble. automobile,
    # petrolm. petroleum, geotechncl. geotechnical, transportatn.
    # transportation, hydraulcs. hydraulics, pneumatcs. pneumatics,
    # metallrgy. metallurgy, textle. textile, minng. mining.
    text = re.sub(r"\bcivl\.", "civil", text, flags=re.I)
    text = re.sub(r"\bautomoble\.", "automobile", text, flags=re.I)
    text = re.sub(r"\bpetrolm\.", "petroleum", text, flags=re.I)
    text = re.sub(r"\bgeotechncl\.", "geotechnical", text, flags=re.I)
    text = re.sub(r"\btransportatn\.", "transportation", text, flags=re.I)
    text = re.sub(r"\bhydraulcs\.", "hydraulics", text, flags=re.I)
    text = re.sub(r"\bpneumatcs\.", "pneumatics", text, flags=re.I)
    text = re.sub(r"\bmetallrgy\.", "metallurgy", text, flags=re.I)
    text = re.sub(r"\btextle\.", "textile", text, flags=re.I)
    text = re.sub(r"\bminng\.", "mining", text, flags=re.I)
    # Aur vishay/shaakhaayein: aeronautcl. aeronautical, biomedcl.
    # biomedical, mechatroncs. mechatronics, instrumntatn.
    # instrumentation, industrl. industrial, productn. production,
    # qualty. quality, agricultre. agriculture, pharmacolgy.
    # pharmacology, nutritn. nutrition.
    text = re.sub(r"\baeronautcl\.", "aeronautical", text, flags=re.I)
    text = re.sub(r"\bbiomedcl\.", "biomedical", text, flags=re.I)
    text = re.sub(r"\bmechatroncs\.", "mechatronics", text, flags=re.I)
    text = re.sub(r"\binstrumntatn\.", "instrumentation", text, flags=re.I)
    text = re.sub(r"\bindustrl\.", "industrial", text, flags=re.I)
    text = re.sub(r"\bproductn\.", "production", text, flags=re.I)
    text = re.sub(r"\bqualty\.", "quality", text, flags=re.I)
    text = re.sub(r"\bagricultre\.", "agriculture", text, flags=re.I)
    text = re.sub(r"\bpharmacolgy\.", "pharmacology", text, flags=re.I)
    text = re.sub(r"\bnutritn\.", "nutrition", text, flags=re.I)
    # Aur vishay/shaakhaayein: biochemstry. biochemistry,
    # microbiolgy. microbiology, immunolgy. immunology,
    # epidemiolgy. epidemiology, physiolgy. physiology,
    # patholgy. pathology, radiolgy. radiology, cardiolgy.
    # cardiology, neurolgy. neurology, oncolgy. oncology.
    text = re.sub(r"\bbiochemstry\.", "biochemistry", text, flags=re.I)
    text = re.sub(r"\bmicrobiolgy\.", "microbiology", text, flags=re.I)
    text = re.sub(r"\bimmunolgy\.", "immunology", text, flags=re.I)
    text = re.sub(r"\bepidemiolgy\.", "epidemiology", text, flags=re.I)
    text = re.sub(r"\bphysiolgy\.", "physiology", text, flags=re.I)
    text = re.sub(r"\bpatholgy\.", "pathology", text, flags=re.I)
    text = re.sub(r"\bradiolgy\.", "radiology", text, flags=re.I)
    text = re.sub(r"\bcardiolgy\.", "cardiology", text, flags=re.I)
    text = re.sub(r"\bneurolgy\.", "neurology", text, flags=re.I)
    text = re.sub(r"\boncolgy\.", "oncology", text, flags=re.I)
    # Aur vishay/shaakhaayein: gynecolgy. gynecology,
    # dermatolgy. dermatology, ophthalmolgy. ophthalmology,
    # anaesthesiolgy. anaesthesiology, orthopedcs. orthopedics,
    # pediatrcs. pediatrics, geriatrcs. geriatrics,
    # hematolgy. hematology, nephrolgy. nephrology,
    # gastroenterolgy. gastroenterology.
    text = re.sub(r"\bgynecolgy\.", "gynecology", text, flags=re.I)
    text = re.sub(r"\bdermatolgy\.", "dermatology", text, flags=re.I)
    text = re.sub(r"\bophthalmolgy\.", "ophthalmology", text, flags=re.I)
    text = re.sub(r"\banaesthesiolgy\.", "anaesthesiology", text, flags=re.I)
    text = re.sub(r"\borthopedcs\.", "orthopedics", text, flags=re.I)
    text = re.sub(r"\bpediatrcs\.", "pediatrics", text, flags=re.I)
    text = re.sub(r"\bgeriatrcs\.", "geriatrics", text, flags=re.I)
    text = re.sub(r"\bhematolgy\.", "hematology", text, flags=re.I)
    text = re.sub(r"\bnephrolgy\.", "nephrology", text, flags=re.I)
    text = re.sub(r"\bgastroenterolgy\.", "gastroenterology", text, flags=re.I)
    # Aur vishay/shaakhaayein: endocrinolgy. endocrinology,
    # pulmonolgy. pulmonology, rheumatolgy. rheumatology,
    # urolgy. urology, otolaryngolgy. otolaryngology,
    # hepatolgy. hepatology, androlgy. andrology,
    # proctolgy. proctology, psychiatr. psychiatry,
    # obstetrcs. obstetrics.
    text = re.sub(r"\bendocrinolgy\.", "endocrinology", text, flags=re.I)
    text = re.sub(r"\bpulmonolgy\.", "pulmonology", text, flags=re.I)
    text = re.sub(r"\brheumatolgy\.", "rheumatology", text, flags=re.I)
    text = re.sub(r"\burolgy\.", "urology", text, flags=re.I)
    text = re.sub(r"\botolaryngolgy\.", "otolaryngology", text, flags=re.I)
    text = re.sub(r"\bhepatolgy\.", "hepatology", text, flags=re.I)
    text = re.sub(r"\bandrolgy\.", "andrology", text, flags=re.I)
    text = re.sub(r"\bproctolgy\.", "proctology", text, flags=re.I)
    text = re.sub(r"\bpsychiatr\.", "psychiatry", text, flags=re.I)
    text = re.sub(r"\bobstetrcs\.", "obstetrics", text, flags=re.I)
    # Aur vishay/shaakhaayein: neonatolgy. neonatology,
    # gerontolgy. gerontology, toxiclgy. toxicology,
    # forensc. forensic, dentstry. dentistry,
    # optomtry. optometry, physiotherpy. physiotherapy,
    # occupatnl. occupational, nursng. nursing,
    # midwifry. midwifery.
    text = re.sub(r"\bneonatolgy\.", "neonatology", text, flags=re.I)
    text = re.sub(r"\bgerontolgy\.", "gerontology", text, flags=re.I)
    text = re.sub(r"\btoxiclgy\.", "toxicology", text, flags=re.I)
    text = re.sub(r"\bforensc\.", "forensic", text, flags=re.I)
    text = re.sub(r"\bdentstry\.", "dentistry", text, flags=re.I)
    text = re.sub(r"\boptomtry\.", "optometry", text, flags=re.I)
    text = re.sub(r"\bphysiotherpy\.", "physiotherapy", text, flags=re.I)
    text = re.sub(r"\boccupatnl\.", "occupational", text, flags=re.I)
    text = re.sub(r"\bnursng\.", "nursing", text, flags=re.I)
    text = re.sub(r"\bmidwifry\.", "midwifery", text, flags=re.I)
    # Aur vishay/shaakhaayein: homoeopthy. homoeopathy,
    # ayurvedc. ayurvedic, veterinry. veterinary,
    # surgcl. surgical, medicl. medical, clinicl. clinical,
    # diagnostc. diagnostic, therapeutc. therapeutic,
    # preventv. preventive, rehabilitatn. rehabilitation.
    text = re.sub(r"\bhomoeopthy\.", "homoeopathy", text, flags=re.I)
    text = re.sub(r"\bayurvedc\.", "ayurvedic", text, flags=re.I)
    text = re.sub(r"\bveterinry\.", "veterinary", text, flags=re.I)
    text = re.sub(r"\bsurgcl\.", "surgical", text, flags=re.I)
    text = re.sub(r"\bmedicl\.", "medical", text, flags=re.I)
    text = re.sub(r"\bclinicl\.", "clinical", text, flags=re.I)
    text = re.sub(r"\bdiagnostc\.", "diagnostic", text, flags=re.I)
    text = re.sub(r"\btherapeutc\.", "therapeutic", text, flags=re.I)
    text = re.sub(r"\bpreventv\.", "preventive", text, flags=re.I)
    text = re.sub(r"\brehabilitatn\.", "rehabilitation", text, flags=re.I)
    # Aur vishay/shaakhaayein: criminolgy. criminology,
    # jurisprudnce. jurisprudence, constitutnl. constitutional,
    # administrtn. administration, legislatn. legislation,
    # judiciry. judiciary, advoccy. advocacy,
    # arbitratn. arbitration, litigatn. litigation,
    # prosecutn. prosecution.
    text = re.sub(r"\bcriminolgy\.", "criminology", text, flags=re.I)
    text = re.sub(r"\bjurisprudnce\.", "jurisprudence", text, flags=re.I)
    text = re.sub(r"\bconstitutnl\.", "constitutional", text, flags=re.I)
    text = re.sub(r"\badministrtn\.", "administration", text, flags=re.I)
    text = re.sub(r"\blegislatn\.", "legislation", text, flags=re.I)
    text = re.sub(r"\bjudiciry\.", "judiciary", text, flags=re.I)
    text = re.sub(r"\badvoccy\.", "advocacy", text, flags=re.I)
    text = re.sub(r"\barbitratn\.", "arbitration", text, flags=re.I)
    text = re.sub(r"\blitigatn\.", "litigation", text, flags=re.I)
    text = re.sub(r"\bprosecutn\.", "prosecution", text, flags=re.I)
    # Aur vishay/shaakhaayein: jrnalism. journalism,
    # advertisng. advertising, broadcastng. broadcasting,
    # publishng. publishing, editoral. editorial,
    # photogrphy. photography, cinematogrphy. cinematography,
    # animatn. animation, illustratn. illustration,
    # typogrphy. typography.
    text = re.sub(r"\bjrnalism\.", "journalism", text, flags=re.I)
    text = re.sub(r"\badvertisng\.", "advertising", text, flags=re.I)
    text = re.sub(r"\bbroadcastng\.", "broadcasting", text, flags=re.I)
    text = re.sub(r"\bpublishng\.", "publishing", text, flags=re.I)
    text = re.sub(r"\beditoral\.", "editorial", text, flags=re.I)
    text = re.sub(r"\bphotogrphy\.", "photography", text, flags=re.I)
    text = re.sub(r"\bcinematogrphy\.", "cinematography", text, flags=re.I)
    text = re.sub(r"\banimatn\.", "animation", text, flags=re.I)
    text = re.sub(r"\billustratn\.", "illustration", text, flags=re.I)
    text = re.sub(r"\btypogrphy\.", "typography", text, flags=re.I)
    # Kala/performing arts: sculptre. sculpture,
    # paintng. painting, dancng. dancing,
    # theatrcal. theatrical, choreogrphy. choreography,
    # calligrphy. calligraphy, printmakng. printmaking,
    # instrumntal. instrumental, vocalst. vocalist,
    # rehearsl. rehearsal.
    text = re.sub(r"\bsculptre\.", "sculpture", text, flags=re.I)
    text = re.sub(r"\bpaintng\.", "painting", text, flags=re.I)
    text = re.sub(r"\bdancng\.", "dancing", text, flags=re.I)
    text = re.sub(r"\btheatrcal\.", "theatrical", text, flags=re.I)
    text = re.sub(r"\bchoreogrphy\.", "choreography", text, flags=re.I)
    text = re.sub(r"\bcalligrphy\.", "calligraphy", text, flags=re.I)
    text = re.sub(r"\bprintmakng\.", "printmaking", text, flags=re.I)
    text = re.sub(r"\binstrumntal\.", "instrumental", text, flags=re.I)
    text = re.sub(r"\bvocalst\.", "vocalist", text, flags=re.I)
    text = re.sub(r"\brehearsl\.", "rehearsal", text, flags=re.I)
    # Khel: athletcs. athletics, gymnastcs. gymnastics,
    # wrestlng. wrestling, boxng. boxing, swimmng. swimming,
    # marathn. marathon, tournamnt. tournament,
    # championshp. championship, olympcs. olympics,
    # stadim. stadium.
    text = re.sub(r"\bathletcs\.", "athletics", text, flags=re.I)
    text = re.sub(r"\bgymnastcs\.", "gymnastics", text, flags=re.I)
    text = re.sub(r"\bwrestlng\.", "wrestling", text, flags=re.I)
    text = re.sub(r"\bboxng\.", "boxing", text, flags=re.I)
    text = re.sub(r"\bswimmng\.", "swimming", text, flags=re.I)
    text = re.sub(r"\bmarathn\.", "marathon", text, flags=re.I)
    text = re.sub(r"\btournamnt\.", "tournament", text, flags=re.I)
    text = re.sub(r"\bchampionshp\.", "championship", text, flags=re.I)
    text = re.sub(r"\bolympcs\.", "olympics", text, flags=re.I)
    text = re.sub(r"\bstadim\.", "stadium", text, flags=re.I)
    # Paryavaran: ecolgy. ecology, climatolgy. climatology,
    # meteorolgy. meteorology, hydrolgy. hydrology,
    # forstry. forestry, horticultre. horticulture,
    # fishries. fisheries, irrigatn. irrigation,
    # conservatn. conservation, sustainablty. sustainability.
    text = re.sub(r"\becolgy\.", "ecology", text, flags=re.I)
    text = re.sub(r"\bclimatolgy\.", "climatology", text, flags=re.I)
    text = re.sub(r"\bmeteorolgy\.", "meteorology", text, flags=re.I)
    text = re.sub(r"\bhydrolgy\.", "hydrology", text, flags=re.I)
    text = re.sub(r"\bforstry\.", "forestry", text, flags=re.I)
    text = re.sub(r"\bhorticultre\.", "horticulture", text, flags=re.I)
    text = re.sub(r"\bfishries\.", "fisheries", text, flags=re.I)
    text = re.sub(r"\birrigatn\.", "irrigation", text, flags=re.I)
    text = re.sub(r"\bconservatn\.", "conservation", text, flags=re.I)
    text = re.sub(r"\bsustainablty\.", "sustainability", text, flags=re.I)
    # Vanijya-vitt: bankng. banking, financal. financial,
    # investmnt. investment, insuranc. insurance,
    # taxatn. taxation, auditng. auditing, budgetng. budgeting,
    # entreprenrship. entrepreneurship, commercal. commercial,
    # retailng. retailing.
    text = re.sub(r"\bbankng\.", "banking", text, flags=re.I)
    text = re.sub(r"\bfinancal\.", "financial", text, flags=re.I)
    text = re.sub(r"\binvestmnt\.", "investment", text, flags=re.I)
    text = re.sub(r"\binsuranc\.", "insurance", text, flags=re.I)
    text = re.sub(r"\btaxatn\.", "taxation", text, flags=re.I)
    text = re.sub(r"\bauditng\.", "auditing", text, flags=re.I)
    text = re.sub(r"\bbudgetng\.", "budgeting", text, flags=re.I)
    text = re.sub(r"\bentreprenrship\.", "entrepreneurship", text, flags=re.I)
    text = re.sub(r"\bcommercal\.", "commercial", text, flags=re.I)
    text = re.sub(r"\bretailng\.", "retailing", text, flags=re.I)
    # Logistics-supply: transprt. transport, logistcs. logistics,
    # warehousng. warehousing, shippng. shipping, delivry. delivery,
    # inventry. inventory, distributn. distribution,
    # manufactrng. manufacturing, productivty. productivity,
    # efficiancy. efficiency.
    text = re.sub(r"\btransprt\.", "transport", text, flags=re.I)
    text = re.sub(r"\blogistcs\.", "logistics", text, flags=re.I)
    text = re.sub(r"\bwarehousng\.", "warehousing", text, flags=re.I)
    text = re.sub(r"\bshippng\.", "shipping", text, flags=re.I)
    text = re.sub(r"\bdelivry\.", "delivery", text, flags=re.I)
    text = re.sub(r"\binventry\.", "inventory", text, flags=re.I)
    text = re.sub(r"\bdistributn\.", "distribution", text, flags=re.I)
    text = re.sub(r"\bmanufactrng\.", "manufacturing", text, flags=re.I)
    text = re.sub(r"\bproductivty\.", "productivity", text, flags=re.I)
    text = re.sub(r"\befficiancy\.", "efficiency", text, flags=re.I)
    # HR-management: trainng. training, leadershp. leadership,
    # motivatn. motivation, appraisel. appraisal,
    # compensatn. compensation, promotn. promotion,
    # resignatn. resignation, terminatn. termination,
    # onboardng. onboarding, departmnt. department.
    text = re.sub(r"\btrainng\.", "training", text, flags=re.I)
    text = re.sub(r"\bleadershp\.", "leadership", text, flags=re.I)
    text = re.sub(r"\bmotivatn\.", "motivation", text, flags=re.I)
    text = re.sub(r"\bappraisel\.", "appraisal", text, flags=re.I)
    text = re.sub(r"\bcompensatn\.", "compensation", text, flags=re.I)
    text = re.sub(r"\bpromotn\.", "promotion", text, flags=re.I)
    text = re.sub(r"\bresignatn\.", "resignation", text, flags=re.I)
    text = re.sub(r"\bterminatn\.", "termination", text, flags=re.I)
    text = re.sub(r"\bonboardng\.", "onboarding", text, flags=re.I)
    text = re.sub(r"\bdepartmnt\.", "department", text, flags=re.I)
    # Civics-polity: democrcy. democracy, parlimnt. parliament,
    # constitutn. constitution, citiznshp. citizenship,
    # fedralism. federalism, republc. republic,
    # legislatur. legislature, executve. executive,
    # amendmnt. amendment, soverignty. sovereignty.
    text = re.sub(r"\bdemocrcy\.", "democracy", text, flags=re.I)
    text = re.sub(r"\bparlimnt\.", "parliament", text, flags=re.I)
    text = re.sub(r"\bconstitutn\.", "constitution", text, flags=re.I)
    text = re.sub(r"\bcitiznshp\.", "citizenship", text, flags=re.I)
    text = re.sub(r"\bfedralism\.", "federalism", text, flags=re.I)
    text = re.sub(r"\brepublc\.", "republic", text, flags=re.I)
    text = re.sub(r"\blegislatur\.", "legislature", text, flags=re.I)
    text = re.sub(r"\bexecutve\.", "executive", text, flags=re.I)
    text = re.sub(r"\bamendmnt\.", "amendment", text, flags=re.I)
    text = re.sub(r"\bsoverignty\.", "sovereignty", text, flags=re.I)
    # History-society: civiliztn. civilization, revolutn. revolution,
    # independnce. independence, coloniztn. colonization,
    # migratn. migration, urbaniztn. urbanization,
    # industrializtn. industrialization, globaliztn. globalization,
    # moderniztn. modernization, secularism. secularism.
    text = re.sub(r"\bciviliztn\.", "civilization", text, flags=re.I)
    text = re.sub(r"\brevolutn\.", "revolution", text, flags=re.I)
    text = re.sub(r"\bindependnce\.", "independence", text, flags=re.I)
    text = re.sub(r"\bcoloniztn\.", "colonization", text, flags=re.I)
    text = re.sub(r"\bmigratn\.", "migration", text, flags=re.I)
    text = re.sub(r"\burbaniztn\.", "urbanization", text, flags=re.I)
    text = re.sub(r"\bindustrializtn\.", "industrialization", text, flags=re.I)
    text = re.sub(r"\bglobaliztn\.", "globalization", text, flags=re.I)
    text = re.sub(r"\bmoderniztn\.", "modernization", text, flags=re.I)
    text = re.sub(r"\bsecularism\.", "secularism", text, flags=re.I)
    # Agriculture: cultivtn. cultivation, harvestng. harvesting,
    # fertilizr. fertilizer, pesticde. pesticide, livestck. livestock,
    # plantatn. plantation, seedlng. seedling, greenhous. greenhouse,
    # monsoon. monsoon, fisheris. fisheries.
    text = re.sub(r"\bcultivtn\.", "cultivation", text, flags=re.I)
    text = re.sub(r"\bharvestng\.", "harvesting", text, flags=re.I)
    text = re.sub(r"\bfertilizr\.", "fertilizer", text, flags=re.I)
    text = re.sub(r"\bpesticde\.", "pesticide", text, flags=re.I)
    text = re.sub(r"\blivestck\.", "livestock", text, flags=re.I)
    text = re.sub(r"\bplantatn\.", "plantation", text, flags=re.I)
    text = re.sub(r"\bseedlng\.", "seedling", text, flags=re.I)
    text = re.sub(r"\bgreenhous\.", "greenhouse", text, flags=re.I)
    text = re.sub(r"\bmonsoon\.", "monsoon", text, flags=re.I)
    text = re.sub(r"\bfisheris\.", "fisheries", text, flags=re.I)
    # Energy: renewabl. renewable, geotherml. geothermal,
    # hydroelectrc. hydroelectric, petrolum. petroleum,
    # generatr. generator, electricty. electricity, voltge. voltage,
    # batteris. batteries, chargng. charging, transmissn. transmission.
    text = re.sub(r"\brenewabl\.", "renewable", text, flags=re.I)
    text = re.sub(r"\bgeotherml\.", "geothermal", text, flags=re.I)
    text = re.sub(r"\bhydroelectrc\.", "hydroelectric", text, flags=re.I)
    text = re.sub(r"\bpetrolum\.", "petroleum", text, flags=re.I)
    text = re.sub(r"\bgeneratr\.", "generator", text, flags=re.I)
    text = re.sub(r"\belectricty\.", "electricity", text, flags=re.I)
    text = re.sub(r"\bvoltge\.", "voltage", text, flags=re.I)
    text = re.sub(r"\bbatteris\.", "batteries", text, flags=re.I)
    text = re.sub(r"\bchargng\.", "charging", text, flags=re.I)
    text = re.sub(r"\btransmissn\.", "transmission", text, flags=re.I)
    # Space: telescop. telescope, satellit. satellite,
    # astronau. astronaut, galaxi. galaxy, univers. universe,
    # constellatn. constellation, asterod. asteroid, meteor. meteor,
    # eclips. eclipse, orbitl. orbital.
    text = re.sub(r"\btelescop\.", "telescope", text, flags=re.I)
    text = re.sub(r"\bsatellit\.", "satellite", text, flags=re.I)
    text = re.sub(r"\bastronau\.", "astronaut", text, flags=re.I)
    text = re.sub(r"\bgalaxi\.", "galaxy", text, flags=re.I)
    text = re.sub(r"\bunivers\.", "universe", text, flags=re.I)
    text = re.sub(r"\bconstellatn\.", "constellation", text, flags=re.I)
    text = re.sub(r"\basterod\.", "asteroid", text, flags=re.I)
    text = re.sub(r"\bmeteor\.", "meteor", text, flags=re.I)
    text = re.sub(r"\beclips\.", "eclipse", text, flags=re.I)
    text = re.sub(r"\borbitl\.", "orbital", text, flags=re.I)
    # Geography: latitud. latitude, longitud. longitude,
    # hemispher. hemisphere, continen. continent, peninsul. peninsula,
    # archipel. archipelago, glacier. glacier, volcan. volcano,
    # earthquak. earthquake, tsunam. tsunami.
    text = re.sub(r"\blatitud\.", "latitude", text, flags=re.I)
    text = re.sub(r"\blongitud\.", "longitude", text, flags=re.I)
    text = re.sub(r"\bhemispher\.", "hemisphere", text, flags=re.I)
    text = re.sub(r"\bcontinen\.", "continent", text, flags=re.I)
    text = re.sub(r"\bpeninsul\.", "peninsula", text, flags=re.I)
    text = re.sub(r"\barchipel\.", "archipelago", text, flags=re.I)
    text = re.sub(r"\bglacier\.", "glacier", text, flags=re.I)
    text = re.sub(r"\bvolcan\.", "volcano", text, flags=re.I)
    text = re.sub(r"\bearthquak\.", "earthquake", text, flags=re.I)
    text = re.sub(r"\btsunam\.", "tsunami", text, flags=re.I)
    # Coast: ocean. ocean, coastl. coastal, harbr. harbour,
    # estuary. estuary, lagoon. lagoon, reef. reef, tidl. tidal,
    # seabed. seabed, shorelne. shoreline, cliff. cliff.
    text = re.sub(r"\bocean\.", "ocean", text, flags=re.I)
    text = re.sub(r"\bcoastl\.", "coastal", text, flags=re.I)
    text = re.sub(r"\bharbr\.", "harbour", text, flags=re.I)
    text = re.sub(r"\bestuary\.", "estuary", text, flags=re.I)
    text = re.sub(r"\blagoon\.", "lagoon", text, flags=re.I)
    text = re.sub(r"\breef\.", "reef", text, flags=re.I)
    text = re.sub(r"\btidl\.", "tidal", text, flags=re.I)
    text = re.sub(r"\bseabed\.", "seabed", text, flags=re.I)
    text = re.sub(r"\bshorelne\.", "shoreline", text, flags=re.I)
    text = re.sub(r"\bcliff\.", "cliff", text, flags=re.I)
    # Weather: rainfall. rainfall, humidty. humidity, forcast. forecast,
    # drought. drought, floodng. flooding, storm. storm, breez. breeze,
    # sunshne. sunshine, cloud. cloud, pressur. pressure.
    text = re.sub(r"\brainfall\.", "rainfall", text, flags=re.I)
    text = re.sub(r"\bhumidty\.", "humidity", text, flags=re.I)
    text = re.sub(r"\bforcast\.", "forecast", text, flags=re.I)
    text = re.sub(r"\bdrought\.", "drought", text, flags=re.I)
    text = re.sub(r"\bfloodng\.", "flooding", text, flags=re.I)
    text = re.sub(r"\bstorm\.", "storm", text, flags=re.I)
    text = re.sub(r"\bbreez\.", "breeze", text, flags=re.I)
    text = re.sub(r"\bsunshne\.", "sunshine", text, flags=re.I)
    text = re.sub(r"\bcloud\.", "cloud", text, flags=re.I)
    text = re.sub(r"\bpressur\.", "pressure", text, flags=re.I)
    # Seasons: winter. winter, summer. summer, autumn. autumn,
    # seasonl. seasonal, temprature. temperature, thunder. thunder,
    # lightning. lightning, hailstorm. hailstorm, foggy. foggy,
    # misty. misty.
    text = re.sub(r"\bwinter\.", "winter", text, flags=re.I)
    text = re.sub(r"\bsummer\.", "summer", text, flags=re.I)
    text = re.sub(r"\bautumn\.", "autumn", text, flags=re.I)
    text = re.sub(r"\bseasonl\.", "seasonal", text, flags=re.I)
    text = re.sub(r"\btemprature\.", "temperature", text, flags=re.I)
    text = re.sub(r"\bthunder\.", "thunder", text, flags=re.I)
    text = re.sub(r"\blightning\.", "lightning", text, flags=re.I)
    text = re.sub(r"\bhailstorm\.", "hailstorm", text, flags=re.I)
    text = re.sub(r"\bfoggy\.", "foggy", text, flags=re.I)
    text = re.sub(r"\bmisty\.", "misty", text, flags=re.I)
    # Landforms: river. river, mountan. mountain, vally. valley,
    # desert. desert, forest. forest, grasslnd. grassland,
    # wetlnd. wetland, waterfal. waterfall, canyon. canyon,
    # plateau. plateau.
    text = re.sub(r"\briver\.", "river", text, flags=re.I)
    text = re.sub(r"\bmountan\.", "mountain", text, flags=re.I)
    text = re.sub(r"\bvally\.", "valley", text, flags=re.I)
    text = re.sub(r"\bdesert\.", "desert", text, flags=re.I)
    text = re.sub(r"\bforest\.", "forest", text, flags=re.I)
    text = re.sub(r"\bgrasslnd\.", "grassland", text, flags=re.I)
    text = re.sub(r"\bwetlnd\.", "wetland", text, flags=re.I)
    text = re.sub(r"\bwaterfal\.", "waterfall", text, flags=re.I)
    text = re.sub(r"\bcanyon\.", "canyon", text, flags=re.I)
    text = re.sub(r"\bplateau\.", "plateau", text, flags=re.I)
    # Plant biology: leaf. leaf, branch. branch, flower. flower,
    # fruit. fruit, photosynthsis. photosynthesis,
    # chlorophyl. chlorophyll, pollinatn. pollination,
    # germinatn. germination, fertilisatn. fertilisation,
    # transpiratn. transpiration.
    text = re.sub(r"\bleaf\.", "leaf", text, flags=re.I)
    text = re.sub(r"\bbranch\.", "branch", text, flags=re.I)
    text = re.sub(r"\bflower\.", "flower", text, flags=re.I)
    text = re.sub(r"\bfruit\.", "fruit", text, flags=re.I)
    text = re.sub(r"\bphotosynthsis\.", "photosynthesis", text, flags=re.I)
    text = re.sub(r"\bchlorophyl\.", "chlorophyll", text, flags=re.I)
    text = re.sub(r"\bpollinatn\.", "pollination", text, flags=re.I)
    text = re.sub(r"\bgerminatn\.", "germination", text, flags=re.I)
    text = re.sub(r"\bfertilisatn\.", "fertilisation", text, flags=re.I)
    text = re.sub(r"\btranspiratn\.", "transpiration", text, flags=re.I)
    # Animal biology: animal. animal, mammal. mammal,
    # reptile. reptile, amphibn. amphibian,
    # vertebrte. vertebrate, invertebrte. invertebrate,
    # predatr. predator, herbivre. herbivore,
    # carnivre. carnivore, habitat. habitat.
    text = re.sub(r"\banimal\.", "animal", text, flags=re.I)
    text = re.sub(r"\bmammal\.", "mammal", text, flags=re.I)
    text = re.sub(r"\breptile\.", "reptile", text, flags=re.I)
    text = re.sub(r"\bamphibn\.", "amphibian", text, flags=re.I)
    text = re.sub(r"\bvertebrte\.", "vertebrate", text, flags=re.I)
    text = re.sub(r"\binvertebrte\.", "invertebrate", text, flags=re.I)
    text = re.sub(r"\bpredatr\.", "predator", text, flags=re.I)
    text = re.sub(r"\bherbivre\.", "herbivore", text, flags=re.I)
    text = re.sub(r"\bcarnivre\.", "carnivore", text, flags=re.I)
    text = re.sub(r"\bhabitat\.", "habitat", text, flags=re.I)
    # Human body/health: skeleton. skeleton, muscl. muscle,
    # nerv. nerve, digestn. digestion,
    # respiratn. respiration, circulatn. circulation,
    # vaccn. vaccine, antibod. antibody,
    # infectn. infection, hormon. hormone.
    text = re.sub(r"\bskeleton\.", "skeleton", text, flags=re.I)
    text = re.sub(r"\bmuscl\.", "muscle", text, flags=re.I)
    text = re.sub(r"\bnerv\.", "nerve", text, flags=re.I)
    text = re.sub(r"\bdigestn\.", "digestion", text, flags=re.I)
    text = re.sub(r"\brespiratn\.", "respiration", text, flags=re.I)
    text = re.sub(r"\bcirculatn\.", "circulation", text, flags=re.I)
    text = re.sub(r"\bvaccn\.", "vaccine", text, flags=re.I)
    text = re.sub(r"\bantibod\.", "antibody", text, flags=re.I)
    text = re.sub(r"\binfectn\.", "infection", text, flags=re.I)
    text = re.sub(r"\bhormon\.", "hormone", text, flags=re.I)
    # Chemistry: atom. atom, molecul. molecule,
    # reactn. reaction, oxidatn. oxidation,
    # acid. acid, alkal. alkali,
    # catalst. catalyst, compound. compound,
    # elemnt. element, solutn. solution.
    text = re.sub(r"\batom\.", "atom", text, flags=re.I)
    text = re.sub(r"\bmolecul\.", "molecule", text, flags=re.I)
    text = re.sub(r"\breactn\.", "reaction", text, flags=re.I)
    text = re.sub(r"\boxidatn\.", "oxidation", text, flags=re.I)
    text = re.sub(r"\bacid\.", "acid", text, flags=re.I)
    text = re.sub(r"\balkal\.", "alkali", text, flags=re.I)
    text = re.sub(r"\bcatalst\.", "catalyst", text, flags=re.I)
    text = re.sub(r"\bcompound\.", "compound", text, flags=re.I)
    text = re.sub(r"\belemnt\.", "element", text, flags=re.I)
    text = re.sub(r"\bsolutn\.", "solution", text, flags=re.I)
    # Physics: veloc. velocity, acceleratn. acceleration,
    # gravit. gravity, frictn. friction,
    # momentm. momentum, kinetc. kinetic,
    # potental. potential, wavelength. wavelength,
    # frequenc. frequency, amplitud. amplitude.
    text = re.sub(r"\bveloc\.", "velocity", text, flags=re.I)
    text = re.sub(r"\bacceleratn\.", "acceleration", text, flags=re.I)
    text = re.sub(r"\bgravit\.", "gravity", text, flags=re.I)
    text = re.sub(r"\bfrictn\.", "friction", text, flags=re.I)
    text = re.sub(r"\bmomentm\.", "momentum", text, flags=re.I)
    text = re.sub(r"\bkinetc\.", "kinetic", text, flags=re.I)
    text = re.sub(r"\bpotental\.", "potential", text, flags=re.I)
    text = re.sub(r"\bwavelength\.", "wavelength", text, flags=re.I)
    text = re.sub(r"\bfrequenc\.", "frequency", text, flags=re.I)
    text = re.sub(r"\bamplitud\.", "amplitude", text, flags=re.I)
    # Optics/electric: refractn. refraction, reflectn. reflection,
    # diffractn. diffraction, interferenc. interference,
    # polarisatn. polarisation, circuit. circuit,
    # resistanc. resistance, capacitanc. capacitance,
    # magnetc. magnetic, conductr. conductor.
    text = re.sub(r"\brefractn\.", "refraction", text, flags=re.I)
    text = re.sub(r"\breflectn\.", "reflection", text, flags=re.I)
    text = re.sub(r"\bdiffractn\.", "diffraction", text, flags=re.I)
    text = re.sub(r"\binterferenc\.", "interference", text, flags=re.I)
    text = re.sub(r"\bpolarisatn\.", "polarisation", text, flags=re.I)
    text = re.sub(r"\bcircuit\.", "circuit", text, flags=re.I)
    text = re.sub(r"\bresistanc\.", "resistance", text, flags=re.I)
    text = re.sub(r"\bcapacitanc\.", "capacitance", text, flags=re.I)
    text = re.sub(r"\bmagnetc\.", "magnetic", text, flags=re.I)
    text = re.sub(r"\bconductr\.", "conductor", text, flags=re.I)
    # Electric/heat: insulatr. insulator, semiconductr. semiconductor,
    # transistr. transistor, oscillatn. oscillation,
    # resonanc. resonance, entrop. entropy,
    # enthalp. enthalpy, adiabatc. adiabatic,
    # conductn. conduction, convectn. convection.
    text = re.sub(r"\binsulatr\.", "insulator", text, flags=re.I)
    text = re.sub(r"\bsemiconductr\.", "semiconductor", text, flags=re.I)
    text = re.sub(r"\btransistr\.", "transistor", text, flags=re.I)
    text = re.sub(r"\boscillatn\.", "oscillation", text, flags=re.I)
    text = re.sub(r"\bresonanc\.", "resonance", text, flags=re.I)
    text = re.sub(r"\bentrop\.", "entropy", text, flags=re.I)
    text = re.sub(r"\benthalp\.", "enthalpy", text, flags=re.I)
    text = re.sub(r"\badiabatc\.", "adiabatic", text, flags=re.I)
    text = re.sub(r"\bconductn\.", "conduction", text, flags=re.I)
    text = re.sub(r"\bconvectn\.", "convection", text, flags=re.I)
    # Heat/fluid: radiatn. radiation, diffusn. diffusion,
    # viscos. viscosity, laminar. laminar,
    # turbulnt. turbulent, isotherml. isothermal,
    # isobaric. isobaric, volumetrc. volumetric,
    # densit. density, porosit. porosity.
    text = re.sub(r"\bradiatn\.", "radiation", text, flags=re.I)
    text = re.sub(r"\bdiffusn\.", "diffusion", text, flags=re.I)
    text = re.sub(r"\bviscos\.", "viscosity", text, flags=re.I)
    text = re.sub(r"\blaminar\.", "laminar", text, flags=re.I)
    text = re.sub(r"\bturbulnt\.", "turbulent", text, flags=re.I)
    text = re.sub(r"\bisotherml\.", "isothermal", text, flags=re.I)
    text = re.sub(r"\bisobaric\.", "isobaric", text, flags=re.I)
    text = re.sub(r"\bvolumetrc\.", "volumetric", text, flags=re.I)
    text = re.sub(r"\bdensit\.", "density", text, flags=re.I)
    text = re.sub(r"\bporosit\.", "porosity", text, flags=re.I)
    # Materials/mechanics: permeab. permeability, compressib. compressibility,
    # elastic. elastic, plastic. plastic,
    # ductil. ductility, tensil. tensile,
    # shear. shear, torsion. torsion,
    # bending. bending, buckling. buckling.
    text = re.sub(r"\bpermeab\.", "permeability", text, flags=re.I)
    text = re.sub(r"\bcompressib\.", "compressibility", text, flags=re.I)
    text = re.sub(r"\belastic\.", "elastic", text, flags=re.I)
    text = re.sub(r"\bplastic\.", "plastic", text, flags=re.I)
    text = re.sub(r"\bductil\.", "ductility", text, flags=re.I)
    text = re.sub(r"\btensil\.", "tensile", text, flags=re.I)
    text = re.sub(r"\bshear\.", "shear", text, flags=re.I)
    text = re.sub(r"\btorsion\.", "torsion", text, flags=re.I)
    text = re.sub(r"\bbending\.", "bending", text, flags=re.I)
    text = re.sub(r"\bbuckling\.", "buckling", text, flags=re.I)
    # Materials/mechanics: torque. torque, deflectn. deflection,
    # strain. strain, stress. stress,
    # fatigue. fatigue, creep. creep,
    # hardnes. hardness, toughnes. toughness,
    # brittle. brittle, malleab. malleability.
    text = re.sub(r"\btorque\.", "torque", text, flags=re.I)
    text = re.sub(r"\bdeflectn\.", "deflection", text, flags=re.I)
    text = re.sub(r"\bstrain\.", "strain", text, flags=re.I)
    text = re.sub(r"\bstress\.", "stress", text, flags=re.I)
    text = re.sub(r"\bfatigue\.", "fatigue", text, flags=re.I)
    text = re.sub(r"\bcreep\.", "creep", text, flags=re.I)
    text = re.sub(r"\bhardnes\.", "hardness", text, flags=re.I)
    text = re.sub(r"\btoughnes\.", "toughness", text, flags=re.I)
    text = re.sub(r"\bbrittle\.", "brittle", text, flags=re.I)
    text = re.sub(r"\bmalleab\.", "malleability", text, flags=re.I)
    # Civil: cement. cement, concrete. concrete,
    # aggreg. aggregate, mortar. mortar,
    # reinforc. reinforcement, foundatn. foundation,
    # column. column, beam. beam,
    # slab. slab, footing. footing.
    text = re.sub(r"\bcement\.", "cement", text, flags=re.I)
    text = re.sub(r"\bconcrete\.", "concrete", text, flags=re.I)
    text = re.sub(r"\baggreg\.", "aggregate", text, flags=re.I)
    text = re.sub(r"\bmortar\.", "mortar", text, flags=re.I)
    text = re.sub(r"\breinforc\.", "reinforcement", text, flags=re.I)
    text = re.sub(r"\bfoundatn\.", "foundation", text, flags=re.I)
    text = re.sub(r"\bcolumn\.", "column", text, flags=re.I)
    text = re.sub(r"\bbeam\.", "beam", text, flags=re.I)
    text = re.sub(r"\bslab\.", "slab", text, flags=re.I)
    text = re.sub(r"\bfooting\.", "footing", text, flags=re.I)
    # Civil aage: truss. truss, girder. girder,
    # pile. pile, retain. retaining wall,
    # embank. embankment, pavemnt. pavement,
    # bitumen. bitumen, asphalt. asphalt,
    # survey. surveying, levell. levelling.
    text = re.sub(r"\btruss\.", "truss", text, flags=re.I)
    text = re.sub(r"\bgirder\.", "girder", text, flags=re.I)
    text = re.sub(r"\bpile\.", "pile", text, flags=re.I)
    text = re.sub(r"\bretain\.", "retaining wall", text, flags=re.I)
    text = re.sub(r"\bembank\.", "embankment", text, flags=re.I)
    text = re.sub(r"\bpavemnt\.", "pavement", text, flags=re.I)
    text = re.sub(r"\bbitumen\.", "bitumen", text, flags=re.I)
    text = re.sub(r"\basphalt\.", "asphalt", text, flags=re.I)
    text = re.sub(r"\bsurvey\.", "surveying", text, flags=re.I)
    text = re.sub(r"\blevell\.", "levelling", text, flags=re.I)
    # drainag. drainage, sewerag. sewerage, hydrolog. hydrology, groundwatr. groundwater, reservoir. reservoir, catchmnt. catchment, runoff. runoff, evaporatn. evaporation, precipitatn. precipitation.
    text = re.sub(r"\bdrainag\.", "drainage", text, flags=re.I)
    text = re.sub(r"\bsewerag\.", "sewerage", text, flags=re.I)
    text = re.sub(r"\bhydrolog\.", "hydrology", text, flags=re.I)
    text = re.sub(r"\bgroundwatr\.", "groundwater", text, flags=re.I)
    text = re.sub(r"\breservoir\.", "reservoir", text, flags=re.I)
    text = re.sub(r"\bcatchmnt\.", "catchment", text, flags=re.I)
    text = re.sub(r"\brunoff\.", "runoff", text, flags=re.I)
    text = re.sub(r"\bevaporatn\.", "evaporation", text, flags=re.I)
    text = re.sub(r"\bprecipitatn\.", "precipitation", text, flags=re.I)
    # pollutn. pollution, contaminatn. contamination, sedimentatn. sedimentation, erosn. erosion, floodpln. floodplain, watershed. watershed, aquifr. aquifer, canal. canal, spillway. spillway, culvert. culvert.
    text = re.sub(r"\bpollutn\.", "pollution", text, flags=re.I)
    text = re.sub(r"\bcontaminatn\.", "contamination", text, flags=re.I)
    text = re.sub(r"\bsedimentatn\.", "sedimentation", text, flags=re.I)
    text = re.sub(r"\berosn\.", "erosion", text, flags=re.I)
    text = re.sub(r"\bfloodpln\.", "floodplain", text, flags=re.I)
    text = re.sub(r"\bwatershed\.", "watershed", text, flags=re.I)
    text = re.sub(r"\baquifr\.", "aquifer", text, flags=re.I)
    text = re.sub(r"\bcanal\.", "canal", text, flags=re.I)
    text = re.sub(r"\bspillway\.", "spillway", text, flags=re.I)
    text = re.sub(r"\bculvert\.", "culvert", text, flags=re.I)
    # chlorinatn. chlorination, disinfectn. disinfection, turbidty. turbidity, alkalinty. alkalinity, filtratn. filtration, coagulatn. coagulation, flocculatn. flocculation, aeratn. aeration, desludg. desludging, clarifir. clarifier.
    text = re.sub(r"\bchlorinatn\.", "chlorination", text, flags=re.I)
    text = re.sub(r"\bdisinfectn\.", "disinfection", text, flags=re.I)
    text = re.sub(r"\bturbidty\.", "turbidity", text, flags=re.I)
    text = re.sub(r"\balkalinty\.", "alkalinity", text, flags=re.I)
    text = re.sub(r"\bfiltratn\.", "filtration", text, flags=re.I)
    text = re.sub(r"\bcoagulatn\.", "coagulation", text, flags=re.I)
    text = re.sub(r"\bflocculatn\.", "flocculation", text, flags=re.I)
    text = re.sub(r"\baeratn\.", "aeration", text, flags=re.I)
    text = re.sub(r"\bdesludg\.", "desludging", text, flags=re.I)
    text = re.sub(r"\bclarifir\.", "clarifier", text, flags=re.I)
    # landfill. landfill, compost. compost, recycl. recycling, biodegrad. biodegradable, effluent. effluent, leachat. leachate, incineratn. incineration, anaerob. anaerobic, aerob. aerobic, biogas. biogas.
    text = re.sub(r"\blandfill\.", "landfill", text, flags=re.I)
    text = re.sub(r"\bcompost\.", "compost", text, flags=re.I)
    text = re.sub(r"\brecycl\.", "recycling", text, flags=re.I)
    text = re.sub(r"\bbiodegrad\.", "biodegradable", text, flags=re.I)
    text = re.sub(r"\beffluent\.", "effluent", text, flags=re.I)
    text = re.sub(r"\bleachat\.", "leachate", text, flags=re.I)
    text = re.sub(r"\bincineratn\.", "incineration", text, flags=re.I)
    text = re.sub(r"\banaerob\.", "anaerobic", text, flags=re.I)
    text = re.sub(r"\baerob\.", "aerobic", text, flags=re.I)
    text = re.sub(r"\bbiogas\.", "biogas", text, flags=re.I)
    # emissn. emission, ozon. ozone, methan. methane, biomass. biomass, solar. solar, fossil. fossil, carbon. carbon, nitrogn. nitrogen, oxygn. oxygen, hydrogn. hydrogen.
    text = re.sub(r"\bemissn\.", "emission", text, flags=re.I)
    text = re.sub(r"\bozon\.", "ozone", text, flags=re.I)
    text = re.sub(r"\bmethan\.", "methane", text, flags=re.I)
    text = re.sub(r"\bbiomass\.", "biomass", text, flags=re.I)
    text = re.sub(r"\bsolar\.", "solar", text, flags=re.I)
    text = re.sub(r"\bfossil\.", "fossil", text, flags=re.I)
    text = re.sub(r"\bcarbon\.", "carbon", text, flags=re.I)
    text = re.sub(r"\bnitrogn\.", "nitrogen", text, flags=re.I)
    text = re.sub(r"\boxygn\.", "oxygen", text, flags=re.I)
    text = re.sub(r"\bhydrogn\.", "hydrogen", text, flags=re.I)
    # turbine. turbine, nuclear. nuclear, deforestatn. deforestation, reforestatn. reforestation, photovolta. photovoltaic, afforestatn. afforestation, desertificatn. desertification, eutrophicatn. eutrophication, salinit. salinity, wetland. wetland.
    text = re.sub(r"\bturbine\.", "turbine", text, flags=re.I)
    text = re.sub(r"\bnuclear\.", "nuclear", text, flags=re.I)
    text = re.sub(r"\bdeforestatn\.", "deforestation", text, flags=re.I)
    text = re.sub(r"\breforestatn\.", "reforestation", text, flags=re.I)
    text = re.sub(r"\bphotovolta\.", "photovoltaic", text, flags=re.I)
    text = re.sub(r"\bafforestatn\.", "afforestation", text, flags=re.I)
    text = re.sub(r"\bdesertificatn\.", "desertification", text, flags=re.I)
    text = re.sub(r"\beutrophicatn\.", "eutrophication", text, flags=re.I)
    text = re.sub(r"\bsalinit\.", "salinity", text, flags=re.I)
    text = re.sub(r"\bwetland\.", "wetland", text, flags=re.I)
    # biodivers. biodiversity, ecosystm. ecosystem, species. species, extinctn. extinction, endangered. endangered, flora. flora, fauna. fauna, vegetatn. vegetation, topsoil. topsoil, humus. humus.
    text = re.sub(r"\bbiodivers\.", "biodiversity", text, flags=re.I)
    text = re.sub(r"\becosystm\.", "ecosystem", text, flags=re.I)
    text = re.sub(r"\bspecies\.", "species", text, flags=re.I)
    text = re.sub(r"\bextinctn\.", "extinction", text, flags=re.I)
    text = re.sub(r"\bendangered\.", "endangered", text, flags=re.I)
    text = re.sub(r"\bflora\.", "flora", text, flags=re.I)
    text = re.sub(r"\bfauna\.", "fauna", text, flags=re.I)
    text = re.sub(r"\bvegetatn\.", "vegetation", text, flags=re.I)
    text = re.sub(r"\btopsoil\.", "topsoil", text, flags=re.I)
    text = re.sub(r"\bhumus\.", "humus", text, flags=re.I)
    # wildlife. wildlife, sanctuary. sanctuary, preservatn. preservation, sustainab. sustainable, nonrenewab. nonrenewable, hydropower. hydropower, windmill. windmill, mangrov. mangrove, savanna. savanna, rainforest. rainforest.
    text = re.sub(r"\bwildlife\.", "wildlife", text, flags=re.I)
    text = re.sub(r"\bsanctuary\.", "sanctuary", text, flags=re.I)
    text = re.sub(r"\bpreservatn\.", "preservation", text, flags=re.I)
    text = re.sub(r"\bsustainab\.", "sustainable", text, flags=re.I)
    text = re.sub(r"\bnonrenewab\.", "nonrenewable", text, flags=re.I)
    text = re.sub(r"\bhydropower\.", "hydropower", text, flags=re.I)
    text = re.sub(r"\bwindmill\.", "windmill", text, flags=re.I)
    text = re.sub(r"\bmangrov\.", "mangrove", text, flags=re.I)
    text = re.sub(r"\bsavanna\.", "savanna", text, flags=re.I)
    text = re.sub(r"\brainforest\.", "rainforest", text, flags=re.I)
    # tundra. tundra, delta. delta, peninsula. peninsula, isthmus. isthmus, archipelago. archipelago, strait. strait, fjord. fjord, atoll. atoll, oasis. oasis, steppe. steppe.
    text = re.sub(r"\btundra\.", "tundra", text, flags=re.I)
    text = re.sub(r"\bdelta\.", "delta", text, flags=re.I)
    text = re.sub(r"\bpeninsula\.", "peninsula", text, flags=re.I)
    text = re.sub(r"\bisthmus\.", "isthmus", text, flags=re.I)
    text = re.sub(r"\barchipelago\.", "archipelago", text, flags=re.I)
    text = re.sub(r"\bstrait\.", "strait", text, flags=re.I)
    text = re.sub(r"\bfjord\.", "fjord", text, flags=re.I)
    text = re.sub(r"\batoll\.", "atoll", text, flags=re.I)
    text = re.sub(r"\boasis\.", "oasis", text, flags=re.I)
    text = re.sub(r"\bsteppe\.", "steppe", text, flags=re.I)
    # cyclone. cyclone, equator. equator, typhoon. typhoon, hurricane. hurricane, tornado. tornado, blizzard. blizzard, avalanche. avalanche, landslide. landslide, whirlpool. whirlpool, thunderstorm. thunderstorm.
    text = re.sub(r"\bcyclone\.", "cyclone", text, flags=re.I)
    text = re.sub(r"\bequator\.", "equator", text, flags=re.I)
    text = re.sub(r"\btyphoon\.", "typhoon", text, flags=re.I)
    text = re.sub(r"\bhurricane\.", "hurricane", text, flags=re.I)
    text = re.sub(r"\btornado\.", "tornado", text, flags=re.I)
    text = re.sub(r"\bblizzard\.", "blizzard", text, flags=re.I)
    text = re.sub(r"\bavalanche\.", "avalanche", text, flags=re.I)
    text = re.sub(r"\blandslide\.", "landslide", text, flags=re.I)
    text = re.sub(r"\bwhirlpool\.", "whirlpool", text, flags=re.I)
    text = re.sub(r"\bthunderstorm\.", "thunderstorm", text, flags=re.I)
    # humidity. humidity, latitude. latitude, longitude. longitude, hemisphere. hemisphere, tropic. tropic, temperate. temperate, arctic. arctic, antarctic. antarctic, volcano. volcano, earthquake. earthquake.
    text = re.sub(r"\bhumidity\.", "humidity", text, flags=re.I)
    text = re.sub(r"\blatitude\.", "latitude", text, flags=re.I)
    text = re.sub(r"\blongitude\.", "longitude", text, flags=re.I)
    text = re.sub(r"\bhemisphere\.", "hemisphere", text, flags=re.I)
    text = re.sub(r"\btropic\.", "tropic", text, flags=re.I)
    text = re.sub(r"\btemperate\.", "temperate", text, flags=re.I)
    text = re.sub(r"\barctic\.", "arctic", text, flags=re.I)
    text = re.sub(r"\bantarctic\.", "antarctic", text, flags=re.I)
    text = re.sub(r"\bvolcano\.", "volcano", text, flags=re.I)
    text = re.sub(r"\bearthquake\.", "earthquake", text, flags=re.I)
    # valley. valley, coast. coast, shore. shore, island. island, continent. continent, mountain. mountain, lake. lake, plain. plain, hill. hill, peak. peak.
    text = re.sub(r"\bvalley\.", "valley", text, flags=re.I)
    text = re.sub(r"\bcoast\.", "coast", text, flags=re.I)
    text = re.sub(r"\bshore\.", "shore", text, flags=re.I)
    text = re.sub(r"\bisland\.", "island", text, flags=re.I)
    text = re.sub(r"\bcontinent\.", "continent", text, flags=re.I)
    text = re.sub(r"\bmountain\.", "mountain", text, flags=re.I)
    text = re.sub(r"\blake\.", "lake", text, flags=re.I)
    text = re.sub(r"\bplain\.", "plain", text, flags=re.I)
    text = re.sub(r"\bhill\.", "hill", text, flags=re.I)
    text = re.sub(r"\bpeak\.", "peak", text, flags=re.I)
    # empire. empire, kingdom. kingdom, dynasty. dynasty, treaty. treaty, constitution. constitution, parliament. parliament, democracy. democracy, republic. republic, monarchy. monarchy, revolution. revolution.
    text = re.sub(r"\bempire\.", "empire", text, flags=re.I)
    text = re.sub(r"\bkingdom\.", "kingdom", text, flags=re.I)
    text = re.sub(r"\bdynasty\.", "dynasty", text, flags=re.I)
    text = re.sub(r"\btreaty\.", "treaty", text, flags=re.I)
    text = re.sub(r"\bconstitution\.", "constitution", text, flags=re.I)
    text = re.sub(r"\bparliament\.", "parliament", text, flags=re.I)
    text = re.sub(r"\bdemocracy\.", "democracy", text, flags=re.I)
    text = re.sub(r"\brepublic\.", "republic", text, flags=re.I)
    text = re.sub(r"\bmonarchy\.", "monarchy", text, flags=re.I)
    text = re.sub(r"\brevolution\.", "revolution", text, flags=re.I)
    # independence. independence, freedom. freedom, liberty. liberty, justice. justice, equality. equality, fraternity. fraternity, sovereignty. sovereignty, secular. secular, socialist. socialist, federal. federal.
    text = re.sub(r"\bindependence\.", "independence", text, flags=re.I)
    text = re.sub(r"\bfreedom\.", "freedom", text, flags=re.I)
    text = re.sub(r"\bliberty\.", "liberty", text, flags=re.I)
    text = re.sub(r"\bjustice\.", "justice", text, flags=re.I)
    text = re.sub(r"\bequality\.", "equality", text, flags=re.I)
    text = re.sub(r"\bfraternity\.", "fraternity", text, flags=re.I)
    text = re.sub(r"\bsovereignty\.", "sovereignty", text, flags=re.I)
    text = re.sub(r"\bsecular\.", "secular", text, flags=re.I)
    text = re.sub(r"\bsocialist\.", "socialist", text, flags=re.I)
    text = re.sub(r"\bfederal\.", "federal", text, flags=re.I)
    # judiciary. judiciary, legislature. legislature, executive. executive, cabinet. cabinet, ministry. ministry, governor. governor, president. president, election. election, voting. voting, ballot. ballot.
    text = re.sub(r"\bjudiciary\.", "judiciary", text, flags=re.I)
    text = re.sub(r"\blegislature\.", "legislature", text, flags=re.I)
    text = re.sub(r"\bexecutive\.", "executive", text, flags=re.I)
    text = re.sub(r"\bcabinet\.", "cabinet", text, flags=re.I)
    text = re.sub(r"\bministry\.", "ministry", text, flags=re.I)
    text = re.sub(r"\bgovernor\.", "governor", text, flags=re.I)
    text = re.sub(r"\bpresident\.", "president", text, flags=re.I)
    text = re.sub(r"\belection\.", "election", text, flags=re.I)
    text = re.sub(r"\bvoting\.", "voting", text, flags=re.I)
    text = re.sub(r"\bballot\.", "ballot", text, flags=re.I)
    # citizen. citizen, citizenship. citizenship, amendment. amendment, referendum. referendum, impeachment. impeachment, ordinance. ordinance, veto. veto, pardon. pardon, preamble. preamble, panchayat. panchayat.
    text = re.sub(r"\bcitizen\.", "citizen", text, flags=re.I)
    text = re.sub(r"\bcitizenship\.", "citizenship", text, flags=re.I)
    text = re.sub(r"\bamendment\.", "amendment", text, flags=re.I)
    text = re.sub(r"\breferendum\.", "referendum", text, flags=re.I)
    text = re.sub(r"\bimpeachment\.", "impeachment", text, flags=re.I)
    text = re.sub(r"\bordinance\.", "ordinance", text, flags=re.I)
    text = re.sub(r"\bveto\.", "veto", text, flags=re.I)
    text = re.sub(r"\bpardon\.", "pardon", text, flags=re.I)
    text = re.sub(r"\bpreamble\.", "preamble", text, flags=re.I)
    text = re.sub(r"\bpanchayat\.", "panchayat", text, flags=re.I)
    # municipality. municipality, mayor. mayor, council. council, ward. ward, district. district, tehsil. tehsil, sarpanch. sarpanch, pradhan. pradhan, collector. collector, magistrate. magistrate.
    text = re.sub(r"\bmunicipality\.", "municipality", text, flags=re.I)
    text = re.sub(r"\bmayor\.", "mayor", text, flags=re.I)
    text = re.sub(r"\bcouncil\.", "council", text, flags=re.I)
    text = re.sub(r"\bward\.", "ward", text, flags=re.I)
    text = re.sub(r"\bdistrict\.", "district", text, flags=re.I)
    text = re.sub(r"\btehsil\.", "tehsil", text, flags=re.I)
    text = re.sub(r"\bsarpanch\.", "sarpanch", text, flags=re.I)
    text = re.sub(r"\bpradhan\.", "pradhan", text, flags=re.I)
    text = re.sub(r"\bcollector\.", "collector", text, flags=re.I)
    text = re.sub(r"\bmagistrate\.", "magistrate", text, flags=re.I)
    # assembly. assembly, senate. senate, congress. congress, opposition. opposition, coalition. coalition, manifesto. manifesto, campaign. campaign, candidate. candidate, constituency. constituency, nomination. nomination.
    text = re.sub(r"\bassembly\.", "assembly", text, flags=re.I)
    text = re.sub(r"\bsenate\.", "senate", text, flags=re.I)
    text = re.sub(r"\bcongress\.", "congress", text, flags=re.I)
    text = re.sub(r"\bopposition\.", "opposition", text, flags=re.I)
    text = re.sub(r"\bcoalition\.", "coalition", text, flags=re.I)
    text = re.sub(r"\bmanifesto\.", "manifesto", text, flags=re.I)
    text = re.sub(r"\bcampaign\.", "campaign", text, flags=re.I)
    text = re.sub(r"\bcandidate\.", "candidate", text, flags=re.I)
    text = re.sub(r"\bconstituency\.", "constituency", text, flags=re.I)
    text = re.sub(r"\bnomination\.", "nomination", text, flags=re.I)
    # budget. budget, taxation. taxation, revenue. revenue, deficit. deficit, surplus. surplus, inflation. inflation, subsidy. subsidy, tariff. tariff, monopoly. monopoly, fiscal. fiscal.
    text = re.sub(r"\bbudget\.", "budget", text, flags=re.I)
    text = re.sub(r"\btaxation\.", "taxation", text, flags=re.I)
    text = re.sub(r"\brevenue\.", "revenue", text, flags=re.I)
    text = re.sub(r"\bdeficit\.", "deficit", text, flags=re.I)
    text = re.sub(r"\bsurplus\.", "surplus", text, flags=re.I)
    text = re.sub(r"\binflation\.", "inflation", text, flags=re.I)
    text = re.sub(r"\bsubsidy\.", "subsidy", text, flags=re.I)
    text = re.sub(r"\btariff\.", "tariff", text, flags=re.I)
    text = re.sub(r"\bmonopoly\.", "monopoly", text, flags=re.I)
    text = re.sub(r"\bfiscal\.", "fiscal", text, flags=re.I)
    # demand. demand, supply. supply, market. market, price. price, trade. trade, export. export, import. import, industry. industry, agriculture. agriculture, employment. employment.
    text = re.sub(r"\bdemand\.", "demand", text, flags=re.I)
    text = re.sub(r"\bsupply\.", "supply", text, flags=re.I)
    text = re.sub(r"\bmarket\.", "market", text, flags=re.I)
    text = re.sub(r"\bprice\.", "price", text, flags=re.I)
    text = re.sub(r"\btrade\.", "trade", text, flags=re.I)
    text = re.sub(r"\bexport\.", "export", text, flags=re.I)
    text = re.sub(r"\bimport\.", "import", text, flags=re.I)
    text = re.sub(r"\bindustry\.", "industry", text, flags=re.I)
    text = re.sub(r"\bagriculture\.", "agriculture", text, flags=re.I)
    text = re.sub(r"\bemployment\.", "employment", text, flags=re.I)
    # poverty. poverty, unemployment. unemployment, wage. wage, salary. salary, labour. labour, capital. capital, investment. investment, savings. savings, banking. banking, insurance. insurance.
    text = re.sub(r"\bpoverty\.", "poverty", text, flags=re.I)
    text = re.sub(r"\bunemployment\.", "unemployment", text, flags=re.I)
    text = re.sub(r"\bwage\.", "wage", text, flags=re.I)
    text = re.sub(r"\bsalary\.", "salary", text, flags=re.I)
    text = re.sub(r"\blabour\.", "labour", text, flags=re.I)
    text = re.sub(r"\bcapital\.", "capital", text, flags=re.I)
    text = re.sub(r"\binvestment\.", "investment", text, flags=re.I)
    text = re.sub(r"\bsavings\.", "savings", text, flags=re.I)
    text = re.sub(r"\bbanking\.", "banking", text, flags=re.I)
    text = re.sub(r"\binsurance\.", "insurance", text, flags=re.I)
    # credit. credit, loan. loan, interest. interest, mortgage. mortgage, pension. pension, dividend. dividend, equity. equity, bond. bond, shareholder. shareholder, bankruptcy. bankruptcy.
    text = re.sub(r"\bcredit\.", "credit", text, flags=re.I)
    text = re.sub(r"\bloan\.", "loan", text, flags=re.I)
    text = re.sub(r"\binterest\.", "interest", text, flags=re.I)
    text = re.sub(r"\bmortgage\.", "mortgage", text, flags=re.I)
    text = re.sub(r"\bpension\.", "pension", text, flags=re.I)
    text = re.sub(r"\bdividend\.", "dividend", text, flags=re.I)
    text = re.sub(r"\bequity\.", "equity", text, flags=re.I)
    text = re.sub(r"\bbond\.", "bond", text, flags=re.I)
    text = re.sub(r"\bshareholder\.", "shareholder", text, flags=re.I)
    text = re.sub(r"\bbankruptcy\.", "bankruptcy", text, flags=re.I)
    # audit. audit, accounting. accounting, ledger. ledger, invoice. invoice, receipt. receipt, profit. profit, loss. loss, asset. asset, liability. liability, expense. expense.
    text = re.sub(r"\baudit\.", "audit", text, flags=re.I)
    text = re.sub(r"\baccounting\.", "accounting", text, flags=re.I)
    text = re.sub(r"\bledger\.", "ledger", text, flags=re.I)
    text = re.sub(r"\binvoice\.", "invoice", text, flags=re.I)
    text = re.sub(r"\breceipt\.", "receipt", text, flags=re.I)
    text = re.sub(r"\bprofit\.", "profit", text, flags=re.I)
    text = re.sub(r"\bloss\.", "loss", text, flags=re.I)
    text = re.sub(r"\basset\.", "asset", text, flags=re.I)
    text = re.sub(r"\bliability\.", "liability", text, flags=re.I)
    text = re.sub(r"\bexpense\.", "expense", text, flags=re.I)
    # depreciation. depreciation, inventory. inventory, turnover. turnover, goodwill. goodwill, merchandise. merchandise, creditor. creditor, debtor. debtor, voucher. voucher, journal. journal, payroll. payroll.
    text = re.sub(r"\bdepreciation\.", "depreciation", text, flags=re.I)
    text = re.sub(r"\binventory\.", "inventory", text, flags=re.I)
    text = re.sub(r"\bturnover\.", "turnover", text, flags=re.I)
    text = re.sub(r"\bgoodwill\.", "goodwill", text, flags=re.I)
    text = re.sub(r"\bmerchandise\.", "merchandise", text, flags=re.I)
    text = re.sub(r"\bcreditor\.", "creditor", text, flags=re.I)
    text = re.sub(r"\bdebtor\.", "debtor", text, flags=re.I)
    text = re.sub(r"\bvoucher\.", "voucher", text, flags=re.I)
    text = re.sub(r"\bjournal\.", "journal", text, flags=re.I)
    text = re.sub(r"\bpayroll\.", "payroll", text, flags=re.I)
    # wholesale. wholesale, retail. retail, distributor. distributor, franchise. franchise, warehouse. warehouse, shipment. shipment, consignment. consignment, brokerage. brokerage, commission. commission, discount. discount.
    text = re.sub(r"\bwholesale\.", "wholesale", text, flags=re.I)
    text = re.sub(r"\bretail\.", "retail", text, flags=re.I)
    text = re.sub(r"\bdistributor\.", "distributor", text, flags=re.I)
    text = re.sub(r"\bfranchise\.", "franchise", text, flags=re.I)
    text = re.sub(r"\bwarehouse\.", "warehouse", text, flags=re.I)
    text = re.sub(r"\bshipment\.", "shipment", text, flags=re.I)
    text = re.sub(r"\bconsignment\.", "consignment", text, flags=re.I)
    text = re.sub(r"\bbrokerage\.", "brokerage", text, flags=re.I)
    text = re.sub(r"\bcommission\.", "commission", text, flags=re.I)
    text = re.sub(r"\bdiscount\.", "discount", text, flags=re.I)
    # branding. branding, packaging. packaging, customer. customer, consumer. consumer, supplier. supplier, manufacturer. manufacturer, producer. producer, partnership. partnership, corporation. corporation, cooperative. cooperative.
    text = re.sub(r"\bbranding\.", "branding", text, flags=re.I)
    text = re.sub(r"\bpackaging\.", "packaging", text, flags=re.I)
    text = re.sub(r"\bcustomer\.", "customer", text, flags=re.I)
    text = re.sub(r"\bconsumer\.", "consumer", text, flags=re.I)
    text = re.sub(r"\bsupplier\.", "supplier", text, flags=re.I)
    text = re.sub(r"\bmanufacturer\.", "manufacturer", text, flags=re.I)
    text = re.sub(r"\bproducer\.", "producer", text, flags=re.I)
    text = re.sub(r"\bpartnership\.", "partnership", text, flags=re.I)
    text = re.sub(r"\bcorporation\.", "corporation", text, flags=re.I)
    text = re.sub(r"\bcooperative\.", "cooperative", text, flags=re.I)
    # entrepreneurship. entrepreneurship, entrepreneur. entrepreneur, startup. startup, venture. venture, investor. investor, stakeholder. stakeholder, director. director, manager. manager, employee. employee, employer. employer.
    text = re.sub(r"\bentrepreneurship\.", "entrepreneurship", text, flags=re.I)
    text = re.sub(r"\bentrepreneur\.", "entrepreneur", text, flags=re.I)
    text = re.sub(r"\bstartup\.", "startup", text, flags=re.I)
    text = re.sub(r"\bventure\.", "venture", text, flags=re.I)
    text = re.sub(r"\binvestor\.", "investor", text, flags=re.I)
    text = re.sub(r"\bstakeholder\.", "stakeholder", text, flags=re.I)
    text = re.sub(r"\bdirector\.", "director", text, flags=re.I)
    text = re.sub(r"\bmanager\.", "manager", text, flags=re.I)
    text = re.sub(r"\bemployee\.", "employee", text, flags=re.I)
    text = re.sub(r"\bemployer\.", "employer", text, flags=re.I)
    # recruitment. recruitment, promotion. promotion, motivation. motivation, leadership. leadership, delegation. delegation, supervision. supervision, coordination. coordination, staffing. staffing, appraisal. appraisal, training. training.
    text = re.sub(r"\brecruitment\.", "recruitment", text, flags=re.I)
    text = re.sub(r"\bpromotion\.", "promotion", text, flags=re.I)
    text = re.sub(r"\bmotivation\.", "motivation", text, flags=re.I)
    text = re.sub(r"\bleadership\.", "leadership", text, flags=re.I)
    text = re.sub(r"\bdelegation\.", "delegation", text, flags=re.I)
    text = re.sub(r"\bsupervision\.", "supervision", text, flags=re.I)
    text = re.sub(r"\bcoordination\.", "coordination", text, flags=re.I)
    text = re.sub(r"\bstaffing\.", "staffing", text, flags=re.I)
    text = re.sub(r"\bappraisal\.", "appraisal", text, flags=re.I)
    text = re.sub(r"\btraining\.", "training", text, flags=re.I)
    # planning. planning, organizing. organizing, controlling. controlling, directing. directing, communication. communication, decision. decision, strategy. strategy, policy. policy, objective. objective, goal. goal.
    text = re.sub(r"\bplanning\.", "planning", text, flags=re.I)
    text = re.sub(r"\borganizing\.", "organizing", text, flags=re.I)
    text = re.sub(r"\bcontrolling\.", "controlling", text, flags=re.I)
    text = re.sub(r"\bdirecting\.", "directing", text, flags=re.I)
    text = re.sub(r"\bcommunication\.", "communication", text, flags=re.I)
    text = re.sub(r"\bdecision\.", "decision", text, flags=re.I)
    text = re.sub(r"\bstrategy\.", "strategy", text, flags=re.I)
    text = re.sub(r"\bpolicy\.", "policy", text, flags=re.I)
    text = re.sub(r"\bobjective\.", "objective", text, flags=re.I)
    text = re.sub(r"\bgoal\.", "goal", text, flags=re.I)
    # College degree aur DBMS normal form sahi bolo. Khaas taur par
    # Ph.D. neeche wale aam Ph. = Phone niyam mein phans kar
    # "PhoneD" ban jata tha, isliye degree pehle pakdo.
    # Bache degree naam bhi akshar-akshar: B.C.A./M.C.A./B.B.A./
    # M.B.A. (warna beech ka B.A. pehle pakda jata tha), M.Phil.,
    # B.Pharma/D.Pharma, B.Arch., LL.B. aur M.D.
    text = re.sub(r"\b([BM])\.?\s*C\.?\s*A\.?(?=$|[\s,;:)\]])",
                  r"\1 C A", text)
    text = re.sub(r"\b([BM])\.?\s*B\.?\s*A\.?(?=$|[\s,;:)\]])",
                  r"\1 B A", text)
    text = re.sub(r"\b([DM])(?:\.Phil|Phil)\.?(?=$|[\s,;:)\]])",
                  r"\1 Phil", text)
    text = re.sub(r"\b([BDM])\.?\s*Pharm(?:a)?\.?(?=$|[\s,;:)\]])",
                  r"\1 Pharma", text)
    # Bache degree/course naam bhi akshar-akshar ya saaf roop mein:
    # MBBS/BDS/BAMS/BHMS/BUMS/BNYS, LLM, BFA/MFA, BSW/MSW, BPT/MPT,
    # BMLT/DMLT, ANM/GNM, ITI, BJMC/MJMC, BHM/BTTM, BTC, DELED vaise
    # ke vaise rehte the aur B.Pharm/D.El.Ed/B.Des/B.Voc/B.Lib/
    # B.P.Ed mein "dot" bola jata tha.
    for _deg in ("MBBS", "BAMS", "BHMS", "BUMS", "BNYS", "BMLT",
                 "DMLT", "BJMC", "MJMC", "BTTM", "DELED", "BDS",
                 "LLM", "BFA", "MFA", "BSW", "MSW", "BPT", "MPT",
                 "ANM", "GNM", "ITI", "BHM", "BTC", "PGDCA",
                 "PGDM", "ADCA", "DCA", "CCC"):
        text = re.sub(r"\b" + _deg + r"\b", " ".join(_deg), text)
    text = re.sub(r"\b([BDM])\.?\s*El\.?\s*Ed\.?(?=$|[\s,;:)\]])",
                  r"\1 El Ed", text)
    # Bache dotted degree roop jinmein "dot" bola jata tha:
    # LL.M., M.Arch, B.Hons/M.Hons, B.Lib.I.Sc/M.Lib.I.Sc,
    # M.V.Sc, B.A.M.S. jaise bindu wale akshar, M.Ch. aur
    # B.Ed./M.Ed. ke aakhir wala bindu. Sirf chipka roop
    # (B.Hons) pakdo, taaki "D. Phil naam" / "M. Arch naam"
    # jaise initial + naam na phansein.
    text = re.sub(r"\b([BM])(?:\.Lib|Lib)\.?\s*I\.?\s*Sc\.?"
                  r"(?=$|[\s,;:)\]])", r"\1 Lib I S C", text)
    for _deg in ("BAMS", "BHMS", "BUMS", "BNYS", "BMLT", "DMLT",
                 "BJMC", "MJMC", "MBBS", "BDS", "MDS"):
        text = re.sub(r"\b" + r"\.?".join(_deg) + r"\.?"
                      r"(?=$|[\s,;:)\]])", " ".join(_deg), text)
    text = re.sub(r"\b([BM])(?:\.Hons|Hons)\.?(?=$|[\s,;:)\]])",
                  r"\1 Hons", text)
    text = re.sub(r"\bM(?:\.Ch|Ch)\.?(?=$|[\s,;:)\]])",
                  "M Ch", text)
    text = re.sub(r"\b([BM])(?:\.Ed|Ed)\.?(?=$|[\s,;:)\]])",
                  r"\1 Ed", text)
    text = re.sub(r"\b([BM])\.?\s*P\.?\s*Ed\.?(?=$|[\s,;:)\]])",
                  r"\1 P Ed", text)
    text = re.sub(r"\b([BM])\.?\s*Des\.?(?=$|[\s,;:)\]])",
                  r"\1 Des", text)
    text = re.sub(r"\b([BM])\.?\s*Voc\.?(?=$|[\s,;:)\]])",
                  r"\1 Voc", text)
    text = re.sub(r"\b([BM])\.?\s*Lib\.?(?=$|[\s,;:)\]])",
                  r"\1 Lib", text)
    text = re.sub(r"\b([BM])\.?\s*Optometry\.?(?=$|[\s,;:)\]])",
                  r"\1 Optometry", text)
    text = re.sub(r"\b([BM])\.?\s*V\.?\s*Sc\.?(?=$|[\s,;:)\]])",
                  r"\1 V S C", text)
    text = re.sub(r"\b([BM])(?:\.Arch|Arch)\.?(?=$|[\s,;:)\]])",
                  r"\1 Arch", text)
    text = re.sub(r"\bLL\.?\s*([BM])\.?(?=$|[\s,;:)\]])",
                  r"L L \1", text)
    text = re.sub(r"\bM\.?\s*D\.?(?=$|[\s,;:)\]])", "M D", text)
    text = re.sub(r"\bPh\.?\s*D\.?(?=$|[\s,;:)\]])", "P H D", text)
    text = re.sub(r"\b([BM])\.?\s*Tech\.?(?=$|[\s,;:)\]])",
                  r"\1 Tech", text)
    text = re.sub(r"\b([BM])\.?\s*Sc\.?(?=$|[\s,;:)\]])",
                  r"\1 S C", text)
    text = re.sub(r"\b([BM])\.?\s*Com\.?(?=$|[\s,;:)\]])",
                  r"\1 Com", text)
    text = re.sub(r"\b([BM])\.?\s*E\.?(?=$|[\s,;:)\]])", r"\1 E", text)
    text = re.sub(r"\b([BM])\.?\s*A\.?(?=$|[\s,;:)\]])", r"\1 A", text)
    for digit, word in (("1", "first"), ("2", "second"), ("3", "third"),
                        ("4", "fourth"), ("5", "fifth")):
        text = re.sub(r"\b" + digit + r"\s*NF\b",
                      word + " normal form", text)
    text = re.sub(r"\bBCNF\b", "B C N F", text)
    # IP address, email, URL aur file naam ke dot professor chhod
    # deta tha ya vaakya ka full stop samajh leta tha: 192.168.1.1,
    # student@example.com, https://example.com/page, notes.pdf.
    text = re.sub(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b",
                  r"\1 dot \2 dot \3 dot \4", text)
    # Version/section wale ank ke dot bhi vaise ke vaise bachte
    # the: Version v2.0, v1.0.152, Python 3.11, Chapter 3.2,
    # Section 2.1.3, Figure 1.2 — awaaz inhe decimal (point)
    # padh sakti hai ya dot chhod sakti hai, jabki professor
    # "3 dot 2" bolta hai. Sirf pehchan wale label ke saath
    # wala bindu-ank badlo, taaki asal decimal (Marks 90.5,
    # Pi 3.14, 1.5 litre, CGPA 8.75) na phanse. Akela v wala
    # roop (v2.0.1) bhi version hi hota hai.
    def _dotted_label(match):
        return (match.group(1) + " "
                + match.group(2).replace(".", " dot "))
    text = re.sub(
        r"\b(version|ver|release|build|chapter|section|unit|"
        r"module|topic|lesson|lecture|figure|table|exercise|"
        r"question|clause|article|rule|appendix|part|level|"
        r"phase|slide|paragraph|para|step|sec|chap|fig|python|java|"
        r"android|windows|node|react|php|mysql|ubuntu|linux)"
        r"\.?\s*[:#]?\s*v?(\d+(?:\.\d+)+)\b",
        _dotted_label, text, flags=re.I)
    text = re.sub(r"\bv(\d+(?:\.\d+)+)\b",
                  lambda m: "v " + m.group(1).replace(".", " dot "),
                  text)
    def _speak_link(m):
        token = m.group(0)
        trail = ""
        while token and token[-1] in ".,;:!?)]":
            trail = token[-1] + trail
            token = token[:-1]
        token = re.sub(r"^https?://", "", token)
        token = token.replace("@", " at ").replace(".", " dot ")
        token = token.replace("/", " slash ").replace("_", " underscore ")
        return token + trail
    text = re.sub(r"https?://\S+|www\.\S+|\S+@\S+", _speak_link, text)
    text = re.sub(r"\b(\w+)\.(pdf|docx?|xlsx?|pptx?|txt|py|js|html|css|"
                  r"json|zip|mp4|png|jpe?g)\b", r"\1 dot \2", text,
                  flags=re.I)
    # Code ki dot-access vaise ki vaisi reh jati thi: obj.name,
    # System.out.println, math.sqrt mein dot gayab/pause ban jata
    # tha. Naam se chipka .naam "dot" bolo; lagatar chain ke liye
    # dohrao. File naam upar, IP/email/URL pehle hi ho chuke;
    # decimal 3.14 aur version 1.2.3 (ank ke baad ank) nahi phanste.
    for _ in range(4):
        new_text = re.sub(r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)\b",
                          r"\1 dot \2", text)
        if new_text == text:
            break
        text = new_text
    # arr[0].name / func().name: band bracket ke baad wala dot bhi.
    text = re.sub(r"([)\]])\.([A-Za-z_]\w*)", r"\1 dot \2", text)
    text = re.sub(r"(?<=\d)\.(?=[A-Za-z_])", " dot ", text)
    # 1st/2nd/3rd professor akshar-akshar bolta tha.
    for num, word in (("1st", "first"), ("2nd", "second"), ("3rd", "third"),
                      ("4th", "fourth"), ("5th", "fifth"), ("6th", "sixth"),
                      ("7th", "seventh"), ("8th", "eighth"),
                      ("9th", "ninth"), ("10th", "tenth"),
                      ("11th", "eleventh"), ("12th", "twelfth")):
        text = re.sub(r"\b" + num + r"\b", word, text, flags=re.I)
    # 13th-31st ordinal bhi poore shabdon mein (15th August, 21st
    # century); upar sirf 1st-12th the, baaki akshar-akshar bante the.
    for num, word in (("13th", "thirteenth"), ("14th", "fourteenth"),
                      ("15th", "fifteenth"), ("16th", "sixteenth"),
                      ("17th", "seventeenth"), ("18th", "eighteenth"),
                      ("19th", "nineteenth"), ("20th", "twentieth"),
                      ("21st", "twenty first"), ("22nd", "twenty second"),
                      ("23rd", "twenty third"), ("24th", "twenty fourth"),
                      ("25th", "twenty fifth"), ("26th", "twenty sixth"),
                      ("27th", "twenty seventh"), ("28th", "twenty eighth"),
                      ("29th", "twenty ninth"), ("30th", "thirtieth"),
                      ("31st", "thirty first"), ("40th", "fortieth"),
                      ("50th", "fiftieth"), ("100th", "hundredth")):
        text = re.sub(r"\b" + num + r"\b", word, text, flags=re.I)
    # Baaki saare ordinal bhi (32nd page, 45th rank, 101st,
    # 1000th): upar ki list ke baad jo bacha, use ank se banao.
    def _ord_repl(m):
        word = _ordinal_word(int(m.group(1)))
        return word if word else m.group(0)
    text = re.sub(r"\b(\d{1,4})(?:st|nd|rd|th)\b", _ord_repl,
                  text, flags=re.I)
    # Bina dot wala Rs bhi rupees bolo (Rs 500 / 500 Rs); chhota
    # rs bhi ank ke saath rupees hi hai (rs 500 / 500 rs). Dot
    # wala Rs. neeche pehle se hai. a/c, c/o, s/o, d/o slash
    # "by" banne se pehle pakdo, warna "a by c" banta tha.
    text = re.sub(r"\bRs\s*(\d+(?:,\d+)*(?:\.\d+)?)", r"\1 rupees",
                  text, flags=re.I)
    text = re.sub(r"(\d)\s*Rs\b", r"\1 rupees", text, flags=re.I)
    text = re.sub(r"\ba/c\b", "account", text, flags=re.I)
    text = re.sub(r"\bc/o\b", "care of", text, flags=re.I)
    text = re.sub(r"\bs/o\b", "son of", text, flags=re.I)
    text = re.sub(r"\bd/o\b", "daughter of", text, flags=re.I)
    # Bina dot wale mahine ank ke saath poore shabdon mein (15 Aug
    # 2026, Aug 15); bina ank ke Aug/Mar jaise shabd aise hi rahein.
    # Dot wala mahina bina ank ke bhi poora bolo (Feb. mein exam,
    # 15 Feb. ko), warna "Feb." vaise ka vaisa rehta tha aur ank
    # wale roop mein fazool dot bach jata tha (15 February. ko).
    # Bina dot wala mahina Hindi sandarbh mein bhi poora bolo
    # (Feb mein, Dec tak); Mar gaya / Jan naam nahi phanste.
    for abbr, word in (("Jan", "January"), ("Feb", "February"),
                       ("Mar", "March"), ("Apr", "April"),
                       ("Jun", "June"), ("Jul", "July"),
                       ("Aug", "August"), ("Sept", "September"),
                       ("Sep", "September"), ("Oct", "October"),
                       ("Nov", "November"), ("Dec", "December")):
        text = re.sub(r"(\d)\s*" + abbr + r"\.(?=[\s,;:]|$)",
                      r"\1 " + word, text)
        text = re.sub(r"\b" + abbr + r"\.\s*(?=\d)", word + " ", text)
        text = re.sub(r"\b" + abbr + r"\.(?=[\s,;:]|$)", word, text)
        text = re.sub(r"\b" + abbr +
                      r"(?=\s+(?:mein|tak|baad|pehle|mahine|month)\b)",
                      word, text)
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
        text = re.sub(r"\b" + abbr + r"\s+(\d)", word + r" \1", text)
    # St. naam se pehle Saint hai (St. Mary school, St. John's
    # college) aur naam/ank ke baad Street (Main St., Park St.,
    # fifth St.); pehle Street wala pakdo, warna St. Mary wala
    # niyam Main St. Kolkata ko bhi Saint bana deta. Stn./Ste.
    # neeche pehle se hain, ve nahi phanste.
    text = re.sub(
        r"\b([A-Z][A-Za-z]*|[A-Z]{2,}|first|second|third|fourth|"
        r"fifth|sixth|seventh|eighth|ninth|tenth|eleventh|"
        r"twelfth|\d+)\s+(?:St|ST)\.(?=[\s,;:]|$)",
        r"\1 Street", text)
    text = re.sub(r"\b(?:St|ST)\.\s+(?=[A-Z])", "Saint ", text)
    # Bina dot wala roop bhi wahi hai: St Mary / ST John school
    # Saint, Main St Kolkata / Park St / fifth St Street. Street
    # pehle pakdo, warna Main St Kolkata Saint ban jayega. Chhota
    # st (st mary, main st) aur akele St hai vaise hi rehte hain,
    # ve variable ya aam shabd ho sakte hain. Naam se pehle bina
    # dot wale Dr/Prof/Mr/Mrs/Ms bhi poore bolo (Dr Sharma,
    # Prof Verma); Dr hai / Mr hai jaise bina naam wale nahi.
    text = re.sub(
        r"\b([A-Z][A-Za-z]*|[A-Z]{2,}|first|second|third|fourth|"
        r"fifth|sixth|seventh|eighth|ninth|tenth|eleventh|"
        r"twelfth|\d+)\s+(?:St|ST)(?=[\s,;:]|$)",
        r"\1 Street", text)
    text = re.sub(r"\b(?:St|ST)\s+(?=[A-Z])", "Saint ", text)
    text = re.sub(r"\bDr\s+(?=[A-Z])", "Doctor ", text)
    text = re.sub(r"\bProf\s+(?=[A-Z])", "Professor ", text)
    text = re.sub(r"\bMrs\s+(?=[A-Z])", "Missus ", text)
    text = re.sub(r"\bMr\s+(?=[A-Z])", "Mister ", text)
    text = re.sub(r"\bMs\s+(?=[A-Z])", "Miss ", text)
    # Bina dot wala vs bhi versus hai (A vs B, India vs
    # Australia); dono taraf shabd/ank ho tabhi, akela vs hai
    # vaise hi rahe. Naam/ank ke baad bina dot Ave/Rd/Blvd bhi
    # Avenue/Road/Boulevard hain (5th Ave, Station Rd); ave hai
    # / rd hai jaise aam roop nahi phanste. ht. ank se pehle
    # height hai (ht. 5 feet), wt. ki tarah.
    text = re.sub(r"(?<=[A-Za-z0-9])\s+vs\s+(?=[A-Za-z0-9])",
                  " versus ", text)
    text = re.sub(
        r"\b([A-Z][A-Za-z]*|[A-Z]{2,}|first|second|third|fourth|"
        r"fifth|sixth|seventh|eighth|ninth|tenth|eleventh|"
        r"twelfth|\d+)\s+Ave(?=[\s,;:]|$)",
        r"\1 Avenue", text)
    text = re.sub(
        r"\b([A-Z][A-Za-z]*|[A-Z]{2,}|\d+)\s+Rd(?=[\s,;:]|$)",
        r"\1 Road", text)
    text = re.sub(
        r"\b([A-Z][A-Za-z]*|[A-Z]{2,}|\d+)\s+Blvd(?=[\s,;:]|$)",
        r"\1 Boulevard", text)
    text = re.sub(r"\b[Hh]t\.(?=\s*\d)", "height", text)
    # Rs.500/- mein dohra rupees banta tha (neeche /- aur Rs. dono
    # rupees jod dete the), isliye ye roop pehle ek baar pakdo.
    # resp./lec./tut./No. of aur dinon ke chhote naam (Mon ko,
    # Tue 10 baje) bhi poore shabdon mein bolo; bina sandarbh ke
    # Sat jaise shabd aise hi rehte hain.
    text = re.sub(r"\bRs\.?\s*(\d[\d,]*)\s*/-", r"\1 rupees", text)
    text = re.sub(r"(\d[\d,]* rupees)\s*/-", r"\1", text)
    text = re.sub(r"\bresp\.", "respectively", text, flags=re.I)
    text = re.sub(r"\blec\.(?=\s*\d)", "lecture", text, flags=re.I)
    text = re.sub(r"\btut\.(?=\s*\d)", "tutorial", text, flags=re.I)
    text = re.sub(r"\bNo\.\s+of\b", "Number of", text)
    for abbr, word in (("Mon", "Monday"), ("Tues", "Tuesday"),
                       ("Tue", "Tuesday"), ("Wed", "Wednesday"),
                       ("Thurs", "Thursday"), ("Thur", "Thursday"),
                       ("Thu", "Thursday"), ("Fri", "Friday"),
                       ("Sat", "Saturday"), ("Sun", "Sunday")):
        text = re.sub(r"\b" + abbr + r"\.(?=\s|$)", word, text)
        text = re.sub(r"\b" + abbr +
                      r"(?=\s+(?:ko|baje|subah|shaam|\d))", word, text)
    # Aam chemical formula akshar-ank tod kar bolo (H2O, CO2,
    # H2SO4), warna professor inhe ek shabd ki tarah padhta hai.
    # Sirf jaane-pehchane formula, taaki A4 paper / B12 vitamin
    # jaise shabd na badlein.
    def _speak_formula(m):
        # H ko aitch bolo, warna neeche wala unit niyam ank ke
        # baad wale H ko henry bana deta hai (C6H12O6).
        parts = re.findall(r"[A-Za-z]|\d+", m.group(0))
        return " ".join("aitch" if p == "H" else p for p in parts)
    # NaCl/HCl/KCl upar wale camelCase niyam se "Na Cl" jaise
    # toot chuke hote hain, isliye unke toote roop bhi pakdo.
    text = re.sub(
        r"\b(?:C6H12O6|H2SO4|CuSO4|CaCO3|Fe2O3|H3PO4|HNO3|"
        r"Na\s?Cl|NaOH|KOH|H\s?Cl|NH3|CH4|CO2|SO2|NO2|H2S|H2O|"
        r"K\s?Cl|CaO|MgO|ZnO|O2|H2|N2)\b", _speak_formula, text)
    # Marks ka fraction "45 by 50" nahi, "45 out of 50" bolo.
    text = re.sub(r"\b(marks?|score)\s+(\d+)\s*/\s*(\d+)\b",
                  r"\1 \2 out of \3", text, flags=re.I)
    # Chhota no. (roll no. 21), Q1 aur vol./ed./art. ank se pehle
    # poore shabdon mein; bina ank ke ye aise hi rehte hain.
    text = re.sub(r"\bno\.(?=\s*\d)", "number", text, flags=re.I)
    # Stats ke quartile Q1/Q2/Q3 "Question 1/2/3" ban jate
    # the. Sirf pakke quartile sandarbh pakdo: teeno ek saath
    # quartile shabd ke paas, IQR wale hisaab mein, ya quartile
    # shabd ke turant paas. Exam wala Q1/Q2/Q3 questions aur
    # akela Q1 nahi phanste.
    text = re.sub(r"\bQ1\s*,\s*Q2\s*,\s*Q3\b"
                  r"(?=[^.]{0,30}\bquartiles?\b)",
                  "quartile 1, quartile 2, quartile 3", text,
                  flags=re.I)
    # IQR hisaab tak Q3 "Q 3 se Q 1" ban chuka hota hai,
    # isliye Q aur ank ke beech space bhi chalega.
    text = re.sub(r"(\bIQR\b[^.]{0,40})",
                  lambda m: re.sub(r"\bQ\s*([123])\b",
                                   r"quartile \1", m.group(1)),
                  text)
    text = re.sub(r"\bQ\s*3\s*(?:-|se)\s*Q\s*1\b"
                  r"(?=[^.]{0,30}\bIQR\b)",
                  "quartile 3 se quartile 1", text)
    text = re.sub(r"\bquartile\s+Q\s*([123])\b", r"quartile \1",
                  text, flags=re.I)
    text = re.sub(r"\bQ\s*([123])\s+quartile\b", r"quartile \1",
                  text, flags=re.I)
    text = re.sub(r"\bQ\.?\s*(\d+)\b", r"Question \1", text)
    text = re.sub(r"\bvol\.(?=\s*\d)", "volume", text, flags=re.I)
    text = re.sub(r"\bed\.(?=\s*\d)", "edition", text, flags=re.I)
    text = re.sub(r"\bart\.(?=\s*\d)", "Article", text, flags=re.I)
    # College/exam ke aam sankshipt shabd sahi bolo: CGPA/SGPA
    # akshar-akshar, sem 5 semester, Unit-3 ka hyphen gayab,
    # 500/- ka slash-minus, Ms./Pvt. Ltd./b/w/p.a. poore shabd.
    # Slash wala niyam neeche hai, isliye b/w aur /- pehle pakdo.
    text = re.sub(r"\bCGPA\b", "C G P A", text)
    text = re.sub(r"\bSGPA\b", "S G P A", text)
    text = re.sub(r"\bGPA\b", "G P A", text)
    # College/tech ke akshar-akshar bole jaane wale sankshipt
    # (CSE/DBMS/CPU/HTML/IIT/UPSC...) vaise ke vaise rehte the,
    # professor inhe ek shabd ki tarah padh sakta hai. Sirf bade
    # akshar wala pakka roop badlo; RAM/GATE/PIN/SIM/LAN/WAN
    # jaise shabd-roop mein bole jaane wale nahi chhuo, aur
    # chhota roop (ai/os/ml aam shabd) bhi nahi phansta.
    for _acro in ("DBMS", "HTML", "UPSC", "CSE", "CPU", "CSS",
                  "SQL", "IIT", "SSC", "API", "URL", "PDF",
                  "USB", "SSD", "HDD", "DSA", "OOP", "ATM",
                  "OTP", "GPS", "LED", "LCD", "OS", "AI",
                  "ML", "JS", "VR", "AR", "DNA", "RNA",
                  "ATP", "IPC", "FIR", "CBSE", "ICSE",
                  "NCERT", "UGC", "AICTE", "GST", "IAS",
                  "IPS", "BNS", "HTTP"):
        text = re.sub(r"\b" + _acro + r"\b",
                      " ".join(_acro), text)
        # Chipka ank wala roop HTML5/CSS3/USB3/API2/HTTP2
        # vaise ka vaisa bachta tha (CSS3 "C ess ess 3" banta
        # tha); akshar alag karke ank bolo.
        text = re.sub(r"\b" + _acro + r"(\d+(?:\.\d+)?)\b",
                      " ".join(_acro) + r" \1", text)
    # ES6/ES2020 bhi chipka bachta tha; sirf ank ke saath wala
    # ES pakdo, akela ES shabd na phanse.
    text = re.sub(r"\bES(\d{1,4})\b", r"E S \1", text)
    text = re.sub(r"\bIoT\b", "I o T", text)
    text = re.sub(r"\bsem\.?(?=\s*\d)", "semester", text, flags=re.I)
    # Chipka hyphen wala roop bhi: sem-5 semester 5.
    text = re.sub(r"\bsem-(\d+)\b", r"semester \1", text,
                  flags=re.I)
    # Baaki hyphen wale heading label bhi vaise ke vaise
    # bachte the: Step-1/Phase-2/Figure-3.2/Table-2/
    # Example-4/Exercise-5.1/Level-3/Class-10, aur
    # Section-5C/Class-10A mein akshar coulomb/ampere ban
    # jata tha. Ank ke saath chipka akshar vaise hi rakho
    # (Section 5C), neeche wala Class/Section placeholder
    # use section-akshar bana dega. Dashamlav wala ank
    # (Figure-3.2) bhi chalega; well-known jaise shabd
    # is list mein nahi hain, woh nahi phanste.
    text = re.sub(
        r"\b(Unit|Chapter|Module|Lecture|Step|Phase|Figure|"
        r"Table|Example|Exercise|Section|Part|Level|Class|"
        r"Grade|Division|Group|Batch|Room|Standard)"
        r"-(\d+(?:\.\d+)?)([A-Za-z])?\b",
        # Dashamlav ka dot yahin bolo, kyunki dot wala niyam
        # is jagah se pehle nikal chuka hota hai.
        lambda m: (m.group(1) + " "
                   + m.group(2).replace(".", " dot ")
                   + (m.group(3) or "")), text, flags=re.I)
    text = re.sub(r"\bFig-(\d+(?:\.\d+)?)\b",
                  lambda m: "Figure "
                  + m.group(1).replace(".", " dot "),
                  text, flags=re.I)
    text = re.sub(r"\bEx-(\d+(?:\.\d+)?)\b",
                  lambda m: "Example "
                  + m.group(1).replace(".", " dot "),
                  text, flags=re.I)
    # K-12 shiksha "K minus 12" banta tha; hyphen hata kar bolo.
    text = re.sub(r"\bK-12\b", "K 12", text)
    # COVID-19 / Omega-3 ka hyphen bhi minus jaisa padha ja sakta
    # hai; naam ke saath ank seedha bolo.
    text = re.sub(r"\bCOVID-19\b", "COVID 19", text, flags=re.I)
    text = re.sub(r"\bOmega-([369])\b", r"Omega \1", text,
                  flags=re.I)
    # Vitamin D3 chipka bachta tha (B12 "B 12" banta tha); D 3 bolo.
    text = re.sub(r"\bVitamin\s+([A-Z])(\d+)\b", r"Vitamin \1 \2",
                  text, flags=re.I)
    # Mudra code INR/USD/EUR/GBP vaise ke vaise bachte the;
    # rakam ke pehle ya baad, poora naam bolo.
    for _code, _name in (("INR", "rupees"), ("USD", "dollars"),
                         ("EUR", "euros"), ("GBP", "pounds")):
        text = re.sub(r"\b" + _code + r"\s*(\d[\d,]*)",
                      r"\1 " + _name, text)
        text = re.sub(r"(\d[\d,]*)\s*" + _code + r"\b",
                      r"\1 " + _name, text)
    # f(x) / g(t) / P(A) bracket vaise ka vaisa bachta tha;
    # "f of x" bolo. Sirf ek-akshar function aur akshar wala
    # argument — print(x) code aur A(2,3) coordinate nahi
    # phanste.
    text = re.sub(r"(?<![\w.])([A-Za-z])\(([A-Za-z](?:\s*,\s*"
                  r"[A-Za-z])*)\)", r"\1 of \2", text)
    # sin(x) / cos(theta) / log(x) ke bracket bhi bachte the
    # (ln(x) pehle se natural log of x banta hai); "sin of x"
    # bolo. Ank wala argument bhi chalega: sin(30).
    text = re.sub(r"\b(sin|cos|tan|cot|sec|cosec|log|exp)"
                  r"\(([^()]{1,20})\)", r"\1 of \2", text,
                  flags=re.I)
    # Code function call ke bracket bachte the: print(x),
    # len(x), range(5), add(a, b), arr.append(x),
    # System.out.println(x) vaise ke vaise; "print of x"
    # bolo. Sirf saada argument (naam/ank/quote wala shabd,
    # comma se alag) — operator wala print(x + y) bracket
    # roop mein hi rahe, student(s) jaisa bahuvachan aur
    # Section 5(a) nahi phanse. Nested call ke liye do baar.
    def _call_repl(match):
        name, inner = match.group(1), match.group(2).strip()
        if inner == "s":
            return match.group(0)
        args = []
        for arg in inner.split(","):
            arg = arg.strip()
            if len(arg) >= 2 and arg[0] == arg[-1] and \
                    arg[0] in "\"'":
                arg = arg[1:-1].strip()
            args.append(arg)
        return name + " of " + ", ".join(args)
    _arg = (r"(?:\"[^\"]{0,40}\"|'[^']{0,40}'|"
            r"[A-Za-z0-9_][A-Za-z0-9_ .]{0,40}?)")
    for _ in range(2):
        # Bracket ke andar space wala call add( a, b ) /
        # frozenset( set 1, 2 ) bracket samet bachta tha;
        # andar ke dono taraf ka space chalo. Naam se chipka
        # bracket hi chahiye, prose "word (something)" aur
        # student(s) bahuvachan ab bhi nahi phanste.
        text = re.sub(
            r"(?<![\w.])([A-Za-z_][A-Za-z0-9_]{1,30})"
            r"\(\s*(" + _arg + r"(?:\s*,\s*" + _arg + r")*)\s*\)",
            _call_repl, text)
    # Roman ank wale hisse (Chapter IV, Unit V, Class XII,
    # Semester VI, Part-II, World War II) ank mein bolo, warna
    # professor inhe akshar-akshar padh deta hai. Sirf bade
    # akshar wala sahi Roman ank aur uske pehle hisse wala
    # shabd ho tabhi badlo — akele I/V/X variable ya pronoun
    # ho sakte hain, woh vaise hi rahen.
    _roman = {"I": "1", "II": "2", "III": "3", "IV": "4",
              "V": "5", "VI": "6", "VII": "7", "VIII": "8",
              "IX": "9", "X": "10", "XI": "11", "XII": "12",
              "XIII": "13", "XIV": "14", "XV": "15",
              "XVI": "16", "XVII": "17", "XVIII": "18",
              "XIX": "19", "XX": "20"}
    text = re.sub(
        r"\b(Chapter|Unit|Part|Semester|Sem|Section|Module|"
        r"Lecture|Book|Volume|Phase|Class|Grade|Level|Paper|"
        r"Appendix)[\s-]+(?-i:(XVIII|XVII|XVI|XIII|XIV|XIX|XV|"
        r"XII|XI|XX|IX|IV|VIII|VII|VI|III|II|X|V|I))\b",
        lambda m: m.group(1) + " " + _roman[m.group(2)], text,
        flags=re.I)
    text = re.sub(r"\b(World War)\s+(?-i:(II|I))\b",
                  lambda m: m.group(1) + " " + _roman[m.group(2)],
                  text, flags=re.I)
    # Naam ke baad wala Roman ank bhi bachta tha: Henry VIII,
    # Elizabeth II, Louis XIV, Type II diabetes, Group II.
    # Bade akshar wale naam/shabd ke baad II-XX wala Roman ank
    # ank mein bolo; akela I/V/X variable/pronoun ho sakta hai,
    # woh nahi phansta. Chapter/Class wale upar pehle ban chuke.
    text = re.sub(
        r"\b([A-Z][a-z]+)\s+(?-i:(XVIII|XVII|XVI|XIII|XIV|XIX|XV|"
        r"XII|XI|XX|IX|IV|VIII|VII|VI|III|II))\b",
        lambda m: m.group(1) + " " + _roman[m.group(2)], text)
    # 2D/3D/4D vaise ke vaise rehte the; ank aur D alag bolo
    # taaki professor "three D" saaf bole.
    text = re.sub(r"\b([234])D\b", r"\1 D", text)
    text = re.sub(r"(₹\s*\d[\d,]*)\s*/-", r"\1", text)
    text = re.sub(r"(\d)\s*/-(?=\s*(?:rupees|rupaye|rupya)\b)",
                  r"\1", text, flags=re.I)
    text = re.sub(r"(\d)\s*/-", r"\1 rupees", text)
    text = re.sub(r"\bMs\.(?=\s*[A-Z])", "Miss", text)
    text = re.sub(r"\bpvt\.?\s*ltd\.?(?=$|[\s,;:)\]])",
                  "Private Limited", text, flags=re.I)
    text = re.sub(r"\bb/w\b", "between", text, flags=re.I)
    text = re.sub(r"\bp\.a\.", "per year", text, flags=re.I)
    text = re.sub(r"\bdept\.", "Department", text, flags=re.I)
    text = re.sub(r"\buniv\.", "University", text, flags=re.I)
    text = re.sub(r"\bgovt\.", "Government", text, flags=re.I)
    # Bina dot wale Dept/Govt/Univ bhi poore bolo (Dept of Physics,
    # Govt school); chhota dept/govt/univ sirf "of" se pehle, taaki
    # aam shabd na phanse.
    text = re.sub(r"\bDept(?=\s+(?:of\b|[A-Z]))", "Department", text)
    text = re.sub(r"\bGovt(?=\s+\w)", "Government", text)
    text = re.sub(r"\bUniv(?=\s+(?:of\b|[A-Z]))", "University", text)
    text = re.sub(r"\b(?:dept|govt|univ)(?=\s+of\b)",
                  lambda m: {"dept": "Department", "govt": "Government",
                             "univ": "University"}[m.group(0)], text)
    text = re.sub(r"\bapprox(?=\s*\d)", "lagbhag", text, flags=re.I)
    # Notes ke bache sankshipt shabd ank se pehle poore shabdon mein:
    # ch. 5 chapter, pg. 12 / p. 12 page, ex. 3 example, prob. 4
    # problem, sol. 5 solution, tbl. 2 table; ank ke baad yr/yrs
    # years. AKTU/AICTE/UGC aur U.P./U.S.A./U.K. akshar-akshar,
    # warna professor inhe ek shabd ki tarah padh deta hai.
    text = re.sub(r"\bch\.(?=\s*\d)", "chapter", text, flags=re.I)
    text = re.sub(r"\bpg\.(?=\s*\d)", "page", text, flags=re.I)
    text = re.sub(r"\bp\.(?=\s*\d)", "page", text, flags=re.I)
    text = re.sub(r"\bex\.(?=\s*\d)", "example", text, flags=re.I)
    text = re.sub(r"\bprob\.(?=\s*\d)", "problem", text, flags=re.I)
    text = re.sub(r"\bsol\.(?=\s*\d)", "solution", text, flags=re.I)
    text = re.sub(r"\btbl\.(?=\s*\d)", "table", text, flags=re.I)
    # Bina dot wale reference sankshipt bhi ank se pehle poore bolo:
    # Fig 2 figure, Eqn 5 equation, Sec 6 section, Chap 4 chapter,
    # Vol 2 volume, pg 11 page. Ank zaroori hai taaki aam shabd
    # (fig khao, sec rukho) na phanse. Dot wale est./imp. aur
    # diff. equation bhi poore; exam. ka fazool dot hatao, vaakya
    # ke ant wala dot (exam. Kal...) bacha rehta hai.
    text = re.sub(r"\bfig(?=\s*\(?\d)", "figure", text, flags=re.I)
    text = re.sub(r"\beqn\.?(?=\s*\(?\d)", "equation", text,
                  flags=re.I)
    # Eq/Eqs bina dot bhi equation(s): Eq 3, eq (3), Eqs 3 aur 4
    # vaise ke vaise rehte the (sirf Eq./Eqs. dot wale bante the).
    text = re.sub(r"\b([Ee]qs?)\.?(?=\s*\(?\d)",
                  lambda m: "equations" if m.group(1).lower()
                  .endswith("s") else "equation", text)
    text = re.sub(r"\bsec(?=\s*\d)", "section", text, flags=re.I)
    text = re.sub(r"\bchap\.?(?=\s*\d)", "chapter", text,
                  flags=re.I)
    text = re.sub(r"\bvol(?=\s*\d)", "volume", text, flags=re.I)
    text = re.sub(r"\bpg(?=\s*\d)", "page", text, flags=re.I)
    text = re.sub(r"\best\.(?=\s*\d)", "estimated", text,
                  flags=re.I)
    text = re.sub(r"\bimp\.(?=\s*\w)", "important", text,
                  flags=re.I)
    text = re.sub(r"\bdiff\.(?=\s+(?:equation|eqn)\b)",
                  "differential", text, flags=re.I)
    text = re.sub(r"\bexam\.(?=\s+[a-z0-9])", "exam", text)
    # Bache reference roop bhi poore bolo: ch 5 (bina dot) chapter,
    # bk. 2 book, pt. 1 part, vols./chaps. ank se pehle volumes/
    # chapters, dot wale eqns./exs. bina ank ke bhi equations/
    # examples, tut. class tutorial, viva. ka fazool dot hatao
    # (vaakya-ant bacha), yr. 2026 year, yrs. of years. Chhote
    # akshar wale din (mon. ko, tue. baje) bhi poore — sirf din
    # wale sandarbh mein, taaki sun/mon jaise shabd na phanse.
    text = re.sub(r"\bch(?=\s*\d)", "chapter", text, flags=re.I)
    text = re.sub(r"\bbks\.?(?=\s*\d)", "books", text, flags=re.I)
    text = re.sub(r"\bbk\.?(?=\s*\d)", "book", text, flags=re.I)
    text = re.sub(r"\bpt\.?(?=\s*\d)", "part", text, flags=re.I)
    text = re.sub(r"\bvols\.?(?=\s*\d)", "volumes", text,
                  flags=re.I)
    text = re.sub(r"\bchaps\.?(?=\s*\d)", "chapters", text,
                  flags=re.I)
    text = re.sub(r"\beqns\.(?=\s*\w)", "equations", text,
                  flags=re.I)
    text = re.sub(r"\bexs\.(?=\s*\w)", "examples", text,
                  flags=re.I)
    text = re.sub(r"\btut\.?(?=\s+(?:class|lecture|session)\b)",
                  "tutorial", text, flags=re.I)
    text = re.sub(r"\bviva\.(?=\s+[a-z0-9])", "viva", text)
    text = re.sub(r"\byr\.(?=\s*\d{4}\b)", "year", text,
                  flags=re.I)
    text = re.sub(r"\byrs\.(?=\s+(?:of|purana|pehle|baad)\b)",
                  "years", text, flags=re.I)
    for abbr, word in (("mon", "Monday"), ("tue", "Tuesday"),
                       ("tues", "Tuesday"), ("wed", "Wednesday"),
                       ("thu", "Thursday"), ("thur", "Thursday"),
                       ("thurs", "Thursday"), ("fri", "Friday"),
                       ("sat", "Saturday"), ("sun", "Sunday")):
        text = re.sub(r"\b" + abbr +
                      r"\.(?=\s+(?:ko|baje|subah|shaam|dopahar|"
                      r"raat|\d))", word, text)
    # Vishay wale dot-sankshipt poore bolo: biol. class biology,
    # chem. lab chemistry, phys. class physics, hist. chapter
    # history, geog. map geography, lit. subject literature,
    # lang. subject language, sci. subject science. Dot zaroori
    # hai taaki lit/lang jaise aam shabd na phanse; maths. ka
    # fazool dot hatao (maths vaise hi bola jata hai). lect. 5
    # lecture, prev. chapter previous, concl. likho conclusion,
    # curr. topic current — curr. sirf topic/chapter/semester/
    # year se pehle, taaki curr. 5 ampere (bijli wala current)
    # galat na bane.
    for abbr, word in (("biol", "biology"), ("chem", "chemistry"),
                       ("phys", "physics"), ("hist", "history"),
                       ("geog", "geography"),
                       ("lit", "literature"),
                       ("lang", "language"), ("sci", "science")):
        text = re.sub(r"\b" + abbr + r"\.(?=\s+\w)", word, text,
                      flags=re.I)
    text = re.sub(r"\bmaths\.(?=\s+[a-z0-9])", "maths", text,
                  flags=re.I)
    text = re.sub(r"\blect\.?(?=\s*\d)", "lecture", text,
                  flags=re.I)
    text = re.sub(r"\bprev\.(?=\s+(?:chapter|topic|class|"
                  r"lecture|year|semester|question|example)\b)",
                  "previous", text, flags=re.I)
    text = re.sub(r"\bconcl\.(?=\s+\w)", "conclusion", text,
                  flags=re.I)
    text = re.sub(r"\bcurr\.(?=\s+(?:topic|chapter|semester|"
                  r"year|class|lecture)\b)", "current", text,
                  flags=re.I)
    # Notice/bank/jagah/naap wale sankshipt poore bolo: appt kal
    # appointment, attn students attention, asst professor
    # assistant (bina dot wale bhi; dot wale appt./attn. pehle se
    # baad mein bhi hain, ye unse pehle pakad leta hai).
    # acct. number account, txn id transaction, ref. book
    # reference (ref no pehle hi Reference Number ban chuka).
    # sch. mein school, hosp. mein hospital, stn. par station —
    # dot zaroori hai taaki aam shabd na phanse. len. 5 length,
    # wid. 3 width, dia. 2 diameter; bina dot wale sirf ank se
    # pehle (len 5, dia 2). "appt hai" jaise akele roop nahi
    # phanste.
    text = re.sub(r"\bappt\.?(?=\s+(?:kal|aaj|parso|with|for|at|"
                  r"on|\d))", "appointment", text, flags=re.I)
    text = re.sub(r"\battn\.?(?=\s+(?:students?|all|class|"
                  r"teachers?|staff)\b)", "attention", text,
                  flags=re.I)
    text = re.sub(r"\basst\.?(?=\s+(?:prof|professor|teacher|"
                  r"manager|clerk|officer)\b)", "assistant",
                  text, flags=re.I)
    text = re.sub(r"\bacct\.?\s+no\.?\b", "account number", text,
                  flags=re.I)
    text = re.sub(r"\btxn\.?\s+no\.?\b", "transaction number",
                  text, flags=re.I)
    text = re.sub(r"\bacct\.?(?=\s+(?:no|number|holder|details|"
                  r"balance|\d))", "account", text, flags=re.I)
    text = re.sub(r"\btxn\.?(?=\s+(?:id|no|number|failed|"
                  r"success|details|\d))", "transaction", text,
                  flags=re.I)
    text = re.sub(r"\bref\.(?=\s+(?:book|chapter|page|table|"
                  r"figure|diagram|notes?)\b)", "reference",
                  text, flags=re.I)
    for abbr, word in (("sch", "school"), ("hosp", "hospital"),
                       ("stn", "station")):
        text = re.sub(r"\b" + abbr + r"\.(?=\s+\w)", word, text,
                      flags=re.I)
    for abbr, word in (("len", "length"), ("wid", "width"),
                       ("dia", "diameter")):
        text = re.sub(r"\b" + abbr + r"\.(?=\s+(?:\d|of\b))",
                      word, text, flags=re.I)
        text = re.sub(r"\b" + abbr + r"(?=\s+\d)", word, text,
                      flags=re.I)
    # Naam/daftar/category wale sankshipt poore bolo: adv. notice
    # advertisement, Adv. Sharma advocate, msg. message, mob./tel.
    # number mobile/telephone, sr./jr. class senior/junior, sr.
    # sec. school senior secondary, asstt. assistant, prin. office
    # principal, lectr. lecturer, retd. retired, mohd. Mohammad.
    # Sh./Smt./Km./Pt./Col./Maj./Capt./Lt./Insp. sirf bade akshar
    # wale naam se pehle (km. doori, pt. 1 part, col. 5 column
    # nahi phanste). Category chhote akshar mein ho to bade akshar
    # karo taaki awaaz akshar-akshar bole: obc category OBC,
    # gen category General. Daftar ke chhote sankshipt bhi bade:
    # dsp/sp/dm/sdm/bdo office. h.o.d./v.p. office poore, p.o. box
    # post office box, late. shri mein fazool dot hata.
    text = re.sub(r"\badv\.?(?=\s+(?:notice|no|number|date)\b)",
                  "advertisement", text, flags=re.I)
    text = re.sub(r"\bAdv\.(?=\s+[A-Z])", "Advocate", text)
    text = re.sub(r"\bmsg\.?(?=\s|$)", "message", text, flags=re.I)
    text = re.sub(r"\bmob\.?(?=\s+(?:no|number|\d))", "mobile",
                  text, flags=re.I)
    text = re.sub(r"\btel\.?(?=\s+(?:no|number|\d))",
                  "telephone", text, flags=re.I)
    text = re.sub(r"\bfax\.(?=\s+(?:no|number)\b)", "fax", text,
                  flags=re.I)
    text = re.sub(r"\bsr\.?(?=\s+(?:class|school|sec|secondary|"
                  r"citizen|teacher|professor)\b)", "senior",
                  text, flags=re.I)
    text = re.sub(r"\bjr\.?(?=\s+(?:class|school|sec|secondary|"
                  r"teacher|professor|clerk)\b)", "junior",
                  text, flags=re.I)
    text = re.sub(r"\bsec\.?(?=\s+school\b)", "secondary", text,
                  flags=re.I)
    text = re.sub(r"\basstt\.?(?=\s|$)", "assistant", text, flags=re.I)
    text = re.sub(r"\bprin\.?(?=\s+(?:office|sir|room|maam|"
                  r"madam)\b)", "principal", text, flags=re.I)
    text = re.sub(r"\blectr\.?(?=\s|$)", "lecturer", text, flags=re.I)
    text = re.sub(r"\bretd\.?(?=\s|$)", "retired", text, flags=re.I)
    text = re.sub(r"\bmohd\.?(?=\s|$)", "Mohammad", text, flags=re.I)
    text = re.sub(r"\bMd\.(?=\s+[A-Z][a-z])", "Mohammad", text)
    text = re.sub(r"\blate\.(?=\s+(?:shri|sh\.|smt\.))", "late",
                  text, flags=re.I)
    text = re.sub(r"\bex\.(?=\s+(?:serviceman|student|teacher|"
                  r"principal|army)\b)", "ex", text, flags=re.I)
    text = re.sub(r"\bincharge\.(?=\s+[a-z])", "incharge", text,
                  flags=re.I)
    for abbr, word in (("Sh", "Shri"), ("Smt", "Shrimati"),
                       ("Pt", "Pandit"), ("Col", "Colonel"),
                       ("Maj", "Major"), ("Capt", "Captain"),
                       ("Lt", "Lieutenant"), ("Insp", "Inspector")):
        text = re.sub(r"\b" + abbr + r"\.(?=\s+[A-Z][a-z])",
                      word, text)
    text = re.sub(r"(?<!\d)(?<!\d\s)\bKm\.(?=\s+[A-Z][a-z])",
                  "Kumari", text)
    text = re.sub(r"\bSi\.(?=\s+[A-Z][a-z])", "Sub Inspector",
                  text)
    text = re.sub(r"\bgen\.?(?=\s+category\b)", "General", text,
                  flags=re.I)
    for abbr in ("obc", "sc", "st", "ews", "pwd", "sebc", "ur",
                 "nt", "ph"):
        text = re.sub(r"\b" + abbr + r"\.?(?=\s+(?:category|"
                      r"quota|certificate|seat|seats)\b)",
                      abbr.upper(), text, flags=re.I)
    for abbr in ("dsp", "sp", "dm", "sdm", "bdo", "ado", "co"):
        text = re.sub(r"\b" + abbr + r"\.?(?=\s+office\b)",
                      abbr.upper(), text, flags=re.I)
    text = re.sub(r"\bh\s+dot\s+o\s+dot\s+d\.?(?=\s|$)",
                  "Head of Department", text, flags=re.I)
    text = re.sub(r"\bv\s+dot\s+p\.(?=\s+(?:office|room|sir)\b)",
                  "Vice Principal", text, flags=re.I)
    text = re.sub(r"\bp\s+dot\s+o\.\s*box\b",
                  "post office box", text, flags=re.I)
    text = re.sub(r"\bpo\.?\s+box\b", "post office box", text,
                  flags=re.I)
    # Ordinal ke baad yr/sem bhi poora bolo: 3rd yr, 5th sem,
    # final yr/sem. Ordinal upar shabd mein badal chuka hota hai
    # (third/fifth), isliye yahan shabd wala roop pakdo.
    _ord = (r"(?:first|second|third|fourth|fifth|sixth|seventh|"
            r"eighth|ninth|tenth|eleventh|twelfth)")
    text = re.sub(r"\b(" + _ord + r")\s+yr\b", r"\1 year",
                  text, flags=re.I)
    text = re.sub(r"\b(" + _ord + r")\s+sem\.?\b",
                  r"\1 semester", text, flags=re.I)
    text = re.sub(r"\bfinal\s+yr\b", "final year", text, flags=re.I)
    text = re.sub(r"\bfinal\s+sem\.?\b", "final semester", text,
                  flags=re.I)
    text = re.sub(r"(?<!\d)1\s*yr\b", "1 year", text, flags=re.I)
    text = re.sub(r"(\d)\s*yrs?\b", r"\1 years", text, flags=re.I)
    text = re.sub(r"\bAKTU\b", "A K T U", text)
    text = re.sub(r"\bUPTU\b", "U P T U", text)
    text = re.sub(r"\bAICTE\b", "A I C T E", text)
    text = re.sub(r"\bUGC\b", "U G C", text)
    text = re.sub(r"\bU\.P\.", "U P", text)
    text = re.sub(r"\bU\.S\.A\.", "U S A", text)
    text = re.sub(r"\bU\.K\.", "U K", text)
    # Unicode board chinh bhi shabdon mein, warna professor inhe
    # chhod deta hai ya ajeeb bolta hai: barabar nahi, teer, guna,
    # bhaag, degree aur bullet.
    text = text.replace("≠", " barabar nahi hai ")
    text = text.replace("≤", " chhota ya barabar ").replace("≥", " bada ya barabar ")
    text = text.replace("→", " se ").replace("←", " ulta disha mein ")
    text = text.replace("↔", " dono taraf ").replace("⟷", " dono taraf ")
    text = text.replace("➜", " se ").replace("➔", " se ")
    # Vector sandarbh mein akshar × akshar cross product hai,
    # guna nahi: a × b vector / r × F torque / q v × B magnetic
    # force "guna" bolta tha. Sirf line mein vector/cross/
    # torque/magnetic/Lorentz shabd ho aur dono taraf ek-ek
    # akshar ho tabhi cross bolo; 2 × 3, 3 × 3 matrix,
    # length × width, a × 2 nahi phanste.
    if re.search(r"\b(?:vector|cross|torque|magnetic|lorentz)\b",
                 text, flags=re.I):
        text = re.sub(r"\b([A-Za-z])\s*×\s*([A-Za-z])\b",
                      r"\1 cross \2", text)
    text = text.replace("×", " guna ").replace("÷", " bhaag ").replace("−", " minus ")
    text = re.sub(r"°\s*C\b", " degree Celsius", text)
    text = re.sub(r"°\s*F\b", " degree Fahrenheit", text)
    # Coordinate disha shabdon mein: 28.6°N pehle "28.6 degree N",
    # 28°36′N "28 degree 36 minuteN" chipka bolta tha. Ank ke
    # saath ° aur turant baad N/S/E/W ho tabhi disha bolo; aam
    # angle 45° aur tapman °C/°F upar pehle pakde ja chuke.
    _direction = {"N": "north", "S": "south",
                  "E": "east", "W": "west"}

    def _dms_word(match):
        word = (match.group(1) + " degree " + match.group(2)
                + " minute")
        if match.group(3):
            word += " " + match.group(3) + " second"
        return word + " " + _direction[match.group(4)]

    text = re.sub(r"(\d{1,3})°\s*(\d{1,2})['′]"
                  r"(?:\s*(\d{1,2})[\"″])?\s*([NSEW])\b",
                  _dms_word, text)
    text = re.sub(r"(\d+(?:\.\d+)?)°\s*([NSEW])\b",
                  lambda m: (m.group(1) + " degree "
                             + _direction[m.group(2)]), text)
    text = text.replace("°", " degree ").replace("•", " ")
    # Roz-marra ke chinh galat bolte the: scale 1:100 ka colon
    # bachta tha, 24/7 "24 by 7", 1000s of students mein s
    # second ban jata tha, height 5'6" vaise ki vaisi, aur
    # Block B-2 / Room 204-B mein hyphen minus banta tha.
    # Scale sirf scale shabd ke saath (samay 10:30 nahi phanse),
    # code-hyphen sirf jagah wale shabd ke baad ya ank ke baad
    # bada akshar ho tab (x-1, COVID-19 nahi phanste).
    text = re.sub(r"\b(scale)\s+(\d+)\s*:\s*(\d+)\b",
                  r"\1 \2 anupaat \3", text, flags=re.I)
    text = re.sub(r"\b(\d+)\s*:\s*(\d+)\s+(scale)\b",
                  r"\1 anupaat \2 \3", text, flags=re.I)
    text = re.sub(r"\b24\s*/\s*7\b", "chaubees saat", text)
    text = re.sub(r"\b1000s(?=\s+of\b)", "thousands", text)
    text = re.sub(r"\b100s(?=\s+of\b)", "hundreds", text)
    text = re.sub(r"(\bdegree\s+\d+)['′](\d+)[\"″]",
                  r"\1 minute \2 second", text)
    text = re.sub(r"(\bdegree\s+\d+)['′]", r"\1 minute", text)
    text = re.sub(r"(?<![°\d])\b(\d{1,2})['′](\d{1,2})"
                  r"(?:[\"″]|inch\b)?(?!\d)",
                  r"\1 feet \2 inch", text)
    # Akela feet/inch chinh bhi bolo: Height 6', Screen 2",
    # 5' ka board, 12" ka scale vaise ke vaise rehte the (sirf
    # joda 5'11" banta tha). Ank ke turant baad chinh ho tabhi;
    # 'hello' uddharan, don't, students' aur saal '99 nahi phanste.
    # Feet ke baad wala in bhi inch hai: 5 ft 6 in = 5 feet 6 inch
    # (5 in the class wala in vaise hi rehta hai).
    text = re.sub(r"(?<![°\d])\b(\d{1,3})['′](?!\d)",
                  r"\1 feet", text)
    text = re.sub(r"\b(\d{1,3})[\"″](?!\d)", r"\1 inch", text)
    text = re.sub(r"(\b(?:feet|ft\.?)\s+\d+)\s+in(?![A-Za-z])",
                  r"\1 inch", text, flags=re.I)
    # Aage wala decimal .5/.25 vaise ka vaisa rehta tha; 0.5
    # roop mein awaaz sahi padhti hai (2.5 pehle se aisa hai).
    # Vaakya-ant dot aur ... ellipsis nahi phanste.
    text = re.sub(r"(?<![\w.])\.(\d)", r"0.\1", text)
    text = re.sub(r"\b(Block|Room|Section|Class|Group|Phase|Tower|"
                  r"Floor|Seat|Row|Gate|Ward|Unit|Hall|Lab|Batch)"
                  r"\s+([A-Z])-(\d+)\b", r"\1 \2 \3", text)
    text = re.sub(r"\b(\d{2,})-([A-Z])(?![A-Za-z])", r"\1 \2", text)
    # Shabd/shabd wala bina-space slash bhaag nahi hota:
    # input/output, hardware/software, client/server sab
    # "input by output" bante the, yes/no aur true/false bhi.
    # Vikalp wale jode "ya" se, baaki lambe shabd-jode aur
    # bade-akshar sankshipt jode (TCP/IP, AC/DC) sirf space se
    # bolo. Asli bhaag bacha rahe: ek-akshar variable a/b,
    # p/q, dy/dx, space wala distance / time, ikai km/hr aur
    # metre/second, trig sin/cos, aur bhautik sutra wale
    # distance/time, force/mass jaise jaane-maane jode.
    text = re.sub(r"\bA/B(?=\s+(?:testing|test)\b)", "A B", text,
                  flags=re.I)
    text = re.sub(r"\bI/O\b", "I O", text)
    _title = {"mr": "Mister", "mister": "Mister", "ms": "Ms",
              "mrs": "Mrs", "miss": "Miss", "dr": "Doctor",
              "doctor": "Doctor", "prof": "Professor",
              "professor": "Professor"}
    text = re.sub(r"\b(Mister|Miss|Mrs|Ms|Mr|Doctor|Dr|"
                  r"Professor|Prof)\.?\s*/\s*"
                  r"(Mister|Miss|Mrs|Ms|Mr|Doctor|Dr|"
                  r"Professor|Prof)\.?",
                  lambda m: _title[m.group(1).lower()] + " ya "
                  + _title[m.group(2).lower()], text)
    _slash_alt = {
        ("yes", "no"), ("true", "false"), ("on", "off"),
        ("pass", "fail"), ("male", "female"), ("right", "wrong"),
        ("correct", "incorrect"), ("either", "or"),
        ("he", "she"), ("his", "her"), ("him", "her"),
        ("up", "down"), ("left", "right"), ("north", "south"),
        ("east", "west"), ("day", "night"), ("hot", "cold"),
        ("high", "low"), ("fast", "slow"), ("before", "after"),
        ("start", "end"), ("first", "last"), ("open", "close"),
        ("open", "closed"), ("present", "absent"),
        ("profit", "loss"), ("debit", "credit"),
        ("import", "export"), ("buy", "sell"),
        ("online", "offline"), ("mother", "father"),
        ("brother", "sister"), ("husband", "wife"),
        ("summer", "winter"), ("morning", "evening"),
        ("alive", "dead"), ("big", "small"),
    }
    _slash_keep = {
        "sin", "cos", "tan", "sec", "cosec", "cot", "log", "ln",
        "exp", "lim", "max", "min", "gcd", "lcm",
        "metre", "metres", "second", "seconds", "hour", "hours",
        "minute", "minutes", "kilogram", "kilograms", "gram",
        "grams", "litre", "litres", "rupees", "newton", "joule",
        "watt", "volt", "ampere", "ohm", "hertz",
        "distance", "displacement", "velocity", "speed", "force",
        "mass", "work", "power", "charge", "current", "voltage",
        "resistance", "energy", "momentum", "acceleration",
        "time", "total", "marks", "score", "area", "volume",
        "length", "weight", "price", "cost",
    }

    def _word_slash(m):
        a, b = m.group(1), m.group(2)
        la, lb = a.lower(), b.lower()
        if (la, lb) in _slash_alt:
            return a + " ya " + b
        if la in _slash_keep or lb in _slash_keep:
            return m.group(0)
        return a + " " + b

    text = re.sub(r"\b([A-Za-z]{3,})/([A-Za-z]{2,})\b",
                  _word_slash, text)
    text = re.sub(r"\b([A-Za-z]{2})/([A-Za-z]{3,})\b",
                  _word_slash, text)
    text = re.sub(r"\b([A-Z]{2,})/([A-Z]{2,})\b", r"\1 \2", text)
    # Akshar-akshar bole jaane wale sankshipt slash se pehle hi
    # phail jaate hain (DNA -> D N A), isliye DNA/RNA, CPU/GPU,
    # HTML/CSS mein upar wala niyam nahi lagta tha aur slash
    # "by" ban jata tha. Phaila hua roop dono taraf pakdo;
    # akela a/b, P/Q bhaag vaise hi rehta hai.
    text = re.sub(r"((?:\b[A-Z] )+[A-Z])\s*/\s*"
                  r"((?:[A-Z] )*[A-Z]|[A-Z]{2,})\b",
                  r"\1 \2", text)
    text = re.sub(r"\b([A-Z]{2,})/((?:[A-Z] )+[A-Z])\b",
                  r"\1 \2", text)
    # CIDR network wala slash bhaag nahi hai: 192.168.1.0/24
    # "192 dot 168 dot 1 dot 0 by 24" bolta tha, jabki networking
    # mein "slash 24" bolte hain. Sirf asal IPv4 (har octet
    # 0-255) + prefix 0-32 pakdo; version 1.2.3/4, fraction
    # 1/2, galat octet/prefix wala roop nahi phansta. Dot
    # pehle se "dot" shabd ban chuka ho to woh roop bhi pakdo.
    def _cidr_repl(m):
        _octets = re.findall(r"\d+", m.group(1))
        if (len(_octets) != 4
                or any(int(o) > 255 for o in _octets)
                or int(m.group(2)) > 32):
            return m.group(0)
        return m.group(1) + " slash " + m.group(2)

    text = re.sub(r"(?<![\d.])(\d{1,3}(?:\s*(?:\.|dot)\s*"
                  r"\d{1,3}){3})\s*/\s*(\d{1,2})(?![\d/])",
                  _cidr_repl, text)
    # Sahi bhinn (proper fraction) Hindi class mein "bata"
    # bolte hain: 1/2 "1 bata 2", 3/4 "3 bata 4" — pehle
    # "1 by 2" bolta tha. Sirf ansh < har, har 2-16 pakdo;
    # marks/rating/page/score sandarbh (5/10 marks, page
    # 5/20, 10/10 rating) aur date/24-7 (upar nipat chuke)
    # nahi phanste.
    def _fraction_repl(m):
        _num, _den = int(m.group(1)), int(m.group(2))
        if not (1 <= _num < _den <= 16):
            return m.group(0)
        _before = m.string[max(0, m.start() - 24):m.start()].lower()
        _after = m.string[m.end():m.end() + 24].lower()
        if re.search(r"\b(page|pages|marks?|score|rating|rank|"
                     r"question|chapter|unit|level|step|dot)\s*$",
                     _before):
            return m.group(0)
        if re.match(r"\s*(marks?|score|rating|percent|%)\b",
                    _after):
            return m.group(0)
        return m.group(1) + " bata " + m.group(2)

    text = re.sub(r"(?<![\d./])(\d{1,2})\s*/\s*(\d{1,2})"
                  r"(?![\d/])", _fraction_repl, text)
    # Bache chinh bhi shabdon mein: chhota/bada, slash, pipe, dollar, at.
    text = text.replace("<", " chhota hai ").replace(">", " bada hai ")
    text = text.replace("/", " by ").replace("|", " ya ")
    text = text.replace("@", " at ")
    # Graph wala joda minus nahi hai: "distance - time graph",
    # "kinetic energy - time graph", "P - V diagram",
    # "stress-strain curve", "velocity - time ka graph" aur
    # "graph of velocity - time" mein neeche wala niyam
    # "minus" bol deta tha. Sirf graph/curve/diagram/plot/
    # chart/characteristic ke turant pehle (ya graph of/mein
    # ke turant baad) wala akshar-joda space se bolo. Ank
    # wala 5 - 10 graph, barabar wala a = b - c graph aur
    # bina graph shabd wala velocity - time / x - y / total
    # - tax asal ghataav hi rehta hai.
    def _graph_pair_repl(m):
        _before = m.string[max(0, m.start() - 40):m.start()]
        if re.search(r"\bbarabar\s*$", _before):
            return m.group(0)
        return m.group(1) + " " + m.group(2)

    text = re.sub(
        r"\b([A-Za-z]+(?: [A-Za-z]+){0,2}?)\s*-\s*"
        r"([A-Za-z]+(?: [A-Za-z]+){0,2}?)"
        r"(?=\s+(?:ka\s+|ki\s+|ke\s+)?"
        r"(?:graphs?|curves?|diagrams?|plots?|charts?|"
        r"characteristics?)\b)",
        _graph_pair_repl, text, flags=re.I)

    def _graph_of_repl(m):
        _after = m.string[m.end():m.end() + 32]
        if re.match(r"\s*(?:barabar|=)", _after):
            return m.group(0)
        return (m.group(1) + " " + m.group(2) + " "
                + m.group(3) + " " + m.group(4))

    text = re.sub(
        r"\b(graphs?|curves?|diagrams?|plots?|charts?)\s+"
        r"(of|mein|par)\s+"
        r"([A-Za-z]+(?: [A-Za-z]+){0,2}?)\s+-\s+"
        r"([A-Za-z]+(?: [A-Za-z]+){0,2}?)"
        r"(?=\s*(?:[.,;:!?]|$|\s+(?:hai|hain|dikhao|dekho|"
        r"banao|samjho|mein|par|ka|ki|ke)\b))",
        _graph_of_repl, text, flags=re.I)
    # Prose wala spaced hyphen minus nahi hai: "Note - important
    # hai", "Chapter 1 - Introduction", "Delhi - Mumbai train",
    # "Dhyaan do - ye important hai" mein neeche wala niyam
    # "minus" bol deta tha, "Note: - important" aur aakhir wala
    # "Hello Professor -" vaise ke vaise bachte the. Sirf pakke
    # prose sandarbh mein comma karo: label shabd, label+ank ke
    # baad bada akshar, dono taraf bade akshar wale naam, ya
    # aas-paas Hindi prose shabd. Asal ghataav x - y, 5 - 3,
    # total - tax, a - b - c, Range 5 - 10 nahi phansta.
    text = re.sub(r"(?<=:) - (?=\S)", " ", text)
    text = re.sub(r"(?<=\S) -(?=\s*(?:[.!?]|$))", "", text,
                  flags=re.M)

    def _prose_dash_repl(m):
        _before = m.string[max(0, m.start() - 48):m.start()]
        _after = m.string[m.end():m.end() + 48]
        _bw = re.findall(r"[A-Za-z]+|\d+[A-Za-z]?", _before)
        _aw = re.findall(r"[A-Za-z]+|\d+[A-Za-z]?", _after)
        if not _bw or not _aw:
            return m.group(0)
        _last, _first = _bw[-1], _aw[0]
        _seg = re.split(r"[.!?\n]", _after, maxsplit=1)[0]
        if re.search(r"\b(barabar|plus|guna|bhaag)\b|=", _seg):
            return m.group(0)
        if re.search(r"\b(chapter|unit|lesson|part|section|"
                     r"topic|lecture|class|question|step|phase|"
                     r"level)\s+\d+[A-Za-z]?$", _before, re.I) \
                and _first[:1].isupper():
            return ", "
        if len(_last) == 1 or len(_first) == 1 \
                or _last[0].isdigit() or _first[0].isdigit():
            # CPU - RAM - ROM: phaila hua sankshipt naam
            # (C P U) ke baad bade akshar wala naam ho to
            # soochi wala dash hai, ghataav nahi.
            if re.search(r"(?:\b[A-Z] )+[A-Z]$", _before) \
                    and re.fullmatch(r"[A-Z]{2,}", _first):
                return ", "
            return m.group(0)
        if _last.lower() in (
                "note", "tip", "warning", "example", "result",
                "input", "output", "hello", "summary", "dhyaan",
                "yaad", "definition", "meaning", "do", "karo",
                "samjho", "dekho", "suno", "rakho"):
            return ", "
        if _first.lower() in (
                "ye", "yeh", "is", "us", "ab", "phir", "toh",
                "matlab", "kyunki", "lekin", "aur"):
            return ", "
        if _last[:1].isupper() and _first[:1].isupper():
            return ", "
        if _last.lower() not in (
                "total", "price", "cost", "marks", "score",
                "sum", "amount", "balance", "income", "expense",
                "profit", "loss") and any(
                w.lower() in ("hai", "hain", "ho", "gaya",
                              "gayi", "karo", "samjho", "padho")
                for w in _aw[1:5]):
            return ", "
        return m.group(0)

    text = re.sub(r"(?<=\S) - (?=\S)", _prose_dash_repl, text)
    # Minus chinh shabdon mein: plus/barabar/guna pehle se shabdon
    # mein hain, par "-" vaise hi reh jata tha (x - y, x = -5,
    # temp -10 degree). Spaces wala ghataav, shuruaat/operator ke
    # baad wala negative, aur ek-akshar variable wala x-1/a-b
    # pakdo; well-known/e-mail/COVID-19/date ke hyphen nahi.
    text = re.sub(r"(?<=[\w)\]]) - (?=-?[\w(\[])", " minus ", text)
    text = re.sub(r"(?<=[\w)\]]) -(?=[\d(\[])", " minus ", text)
    text = re.sub(r"(?<![A-Za-z])([a-zA-Z])-(\d)", r"\1 minus \2",
                  text)
    text = re.sub(r"(?<![A-Za-z])([a-z])-([a-z])(?![a-z])",
                  r"\1 minus \2", text)
    text = re.sub(r"(\d)-(\d)(?=\s+barabar\b)", r"\1 minus \2", text)
    text = re.sub(r"(^|[\s(\[,;:])-(?=[\dA-Za-z(])", r"\1minus ",
                  text, flags=re.M)
    # Ganit/board chinh: power, square root, plus-minus, infinity aur
    # Greek akshar (relational algebra ke sigma/pi, theta join) shabdon
    # mein, warna professor inhe chhod deta hai.
    # Bracket wala exponent x^(1/2) / x^(n+1): bracket hata kar
    # power bolo, andar ka plus/by pehle ban chuka hota hai.
    # Negative exponent x^-1 / e^-x mein minus shabd mein bolo,
    # warna professor "power -1" atka hua bolta tha.
    text = re.sub(r"\^\s*\{\s*([^{}]{1,30}?)\s*\}", r" power \1 ", text)
    text = re.sub(r"\^\s*\(\s*([^()]{1,30}?)\s*\)", r" power \1 ", text)
    text = re.sub(r"\^\s*-\s*(?=[\dA-Za-z(])", " power minus ", text)
    text = re.sub(r"\^\s*(\d+(?:\.\d+)?)", r" power \1", text)
    text = text.replace("^", " power ").replace("√", " square root ")
    text = text.replace("±", " plus minus ").replace("∞", " infinity ")
    text = text.replace("∝", " proportional to ").replace("∈", " belongs to ")
    text = text.replace("∪", " union ").replace("∩", " intersection ")
    for symbol, word in (
        ("π", "pi"), ("σ", "sigma"), ("θ", "theta"), ("λ", "lambda"),
        ("α", "alpha"), ("β", "beta"), ("γ", "gamma"), ("δ", "delta"),
        ("Δ", "delta"), ("∆", "delta"), ("μ", "mu"),
        ("Ω", "omega"), ("φ", "phi"),
        ("ε", "epsilon"), ("ρ", "rho"),
    ):
        text = text.replace(symbol, " " + word + " ")
    # Fractions, square/cube aur logic chinh shabdon mein; Dr./Prof.
    # jaise sankshipt shabd professor akshar-akshar na bole.
    # Superscript akshar power shabdon mein: aⁿ, eˣ, 2ˣ, e⁻ˣ,
    # aⁿ⁺¹, x²ⁿ pehle vaise ke vaise bachte the (e⁻ˣ mein sirf
    # minus bolta, ˣ reh jata). Ank ke baad wala ordinal
    # 1ˢᵗ/2ⁿᵈ/3ʳᵈ/4ᵗʰ power nahi, 1st/2nd/3rd/4th bolo.
    # Sirf akshar wala superscript run pakdo; akela ²/³ square/
    # cube aur ion charge (Fe²⁺) neeche apne niyam se chalenge.
    text = re.sub(r"(\d)ˢᵗ\b", r"\1st", text)
    text = re.sub(r"(\d)ⁿᵈ\b", r"\1nd", text)
    text = re.sub(r"(\d)ʳᵈ\b", r"\1rd", text)
    text = re.sub(r"(\d)ᵗʰ\b", r"\1th", text)
    _sup_letter = dict(zip(
        "ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻ"
        "ᴬᴮᴰᴱᴳᴴᴵᴶᴷᴸᴹᴺᴼᴾᴿᵀᵁⱽᵂ",
        "abcdefghijklmnoprstuvwxyzABDEGHIJKLMNOPRTUVW"))
    _sup_digit_map = dict(zip("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789"))
    _sup_letters = "".join(_sup_letter)
    _sup_digits = "".join(_sup_digit_map)

    def _sup_letter_word(match):
        tokens = []
        for char in match.group(1):
            if char in _sup_digit_map:
                if tokens and tokens[-1].isdigit():
                    tokens[-1] += _sup_digit_map[char]
                else:
                    tokens.append(_sup_digit_map[char])
            elif char == "⁻":
                tokens.append("minus")
            elif char == "⁺":
                tokens.append("plus")
            else:
                tokens.append(_sup_letter[char])
        # x²ⁿ ka "power 2 n" baad mein "square n" ban jata tha
        # (matlab badal jata); ank ke baad akshar guna hai,
        # isliye "power 2 guna n" bolo.
        if (len(tokens) > 1 and tokens[0].isdigit()
                and len(tokens[1]) == 1 and tokens[1].isalpha()):
            # "power 2 guna n" bhi baad mein "square guna n"
            # banta hai, isliye 2/3 shabd mein bolo.
            tokens[0] = {"2": "do", "3": "teen"}.get(
                tokens[0], tokens[0])
            tokens.insert(1, "guna")
        return " power " + " ".join(tokens) + " "

    text = re.sub(
        r"(?<=[A-Za-z0-9\)\]])([⁻⁺]?(?:[" + _sup_letters + r"]"
        r"[" + _sup_letters + _sup_digits + r"⁻⁺]*|"
        r"[" + _sup_digits + r"]+[" + _sup_letters + r"]"
        r"[" + _sup_letters + _sup_digits + r"⁻⁺]*))",
        _sup_letter_word, text)
    # Ion charge wala superscript (Fe²⁺, SO₄²⁻, Na⁺, Cl⁻, e⁻)
    # pehle "Fe square ⁺", "S O 4 square-", "Na⁺" (chinh gayab)
    # aur "Cl power minus" bolta tha. Charge chinh superscript
    # kataar ke aakhir mein ho aur pehle akshar/ank/subscript/
    # bracket ho tabhi "2 plus / 2 minus / plus / minus" bolo;
    # 10⁻³ aur 2⁻¹ mein chinh ke baad superscript ank hai, isliye
    # wo power hi rahenge, sin⁻¹/A⁻¹ upar pehle pakde ja chuke.
    _charge_digit = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")

    def _charge_word(match):
        digits = match.group(1).translate(_charge_digit)
        sign = "plus" if match.group(2) == "⁺" else "minus"
        if digits in ("", "1"):
            return " " + sign + " "
        return " " + digits + " " + sign + " "

    text = re.sub(r"(?<=[A-Za-z0-9₀₁₂₃₄₅₆₇₈₉ₐₑₕₖₗₘₙₚᵣₛₜᵤᵥₓ\)\]])"
                  r"([⁰¹²³⁴⁵⁶⁷⁸⁹]*)([⁺⁻])"
                  r"(?![⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻])",
                  _charge_word, text)
    # Superscript ank power shabdon mein (x⁴, 10⁻³); akela ²/³ square/
    # cube hi rahe. Ye ²/³ wale replace se pehle chale, warna 10⁻³
    # ka ³ pehle cube ban kar power toot jata hai.
    _sup = dict(zip("⁰¹²³⁴⁵⁶⁷⁸⁹⁻", "0123456789-"))

    def _sup_word(match):
        run = match.group(0)
        if run == "²":
            return " square "
        if run == "³":
            return " cube "
        digits = "".join(_sup[c] for c in run)
        if digits.startswith("-"):
            return " power minus " + digits[1:] + " "
        return " power " + digits + " "

    text = re.sub(r"[⁰¹²³⁴⁵⁶⁷⁸⁹⁻]+", _sup_word, text)
    text = text.replace("½", " aadha ").replace("¼", " ek chauthai ")
    text = text.replace("¾", " teen chauthai ").replace("⅓", " ek tihai ")
    text = text.replace("²", " square ").replace("³", " cube ")
    text = text.replace("∀", " for all ").replace("∃", " exists ")
    text = text.replace("∴", " isliye ").replace("∵", " kyunki ")
    text = re.sub(r"\bDr\.", "Doctor", text)
    text = re.sub(r"\bProf\.", "Professor", text)
    text = re.sub(r"\bMr\.", "Mister", text)
    text = re.sub(r"\bMrs\.", "Missus", text)
    text = re.sub(r"\bNo\.(?=\s*\d)", "Number", text)
    # Approx/barabar ke roop, set theory aur calculus chinh bhi
    # shabdon mein: notes mein ≈, ⊂, ∑, ∫ aam hain aur professor
    # inhe bina bole aage badh jata tha.
    text = text.replace("≈", " lagbhag barabar ").replace("≡", " bilkul barabar ")
    text = text.replace("∼", " lagbhag ").replace("≅", " congruent ")
    text = text.replace("⊆", " subset ya barabar ").replace("⊂", " subset ")
    text = text.replace("⊇", " superset ya barabar ").replace("⊃", " superset ")
    text = text.replace("∅", " empty set ").replace("∑", " sum ")
    text = text.replace("∏", " product ").replace("∫", " integral ")
    text = text.replace("∂", " partial ").replace("∇", " nabla ")
    text = text.replace("∠", " angle ").replace("⊥", " perpendicular ")
    text = text.replace("∥", " parallel ")
    # Logic aur double-teer chinh shabdon mein; subscript ank/
    # akshar alag karke bolo. Pehle seedha ank badal dene se
    # H₂O "H2O", CO₂ "CO2", a₁₀ "a10" chipka bachta tha aur
    # aₙ/xₙ ka subscript akshar vaise ka vaisa reh jata tha,
    # jabki saade H2O/CO2 upar "aitch 2 O"/"C O 2" bante hain.
    # Bade aksharon ki kataar bhi alag karo (CO₂ -> C O 2,
    # H₂SO₄ -> H 2 S O 4); log₂/integral wale roop upar
    # pehle hi pakde ja chuke hain, wo nahi phanste.
    text = text.replace("∧", " and ").replace("∨", " or ")
    text = text.replace("¬", " not ").replace("∉", " belongs nahi karta ")
    text = text.replace("⇒", " implies ").replace("⇐", " implied by ")
    text = text.replace("⇔", " if and only if ")
    text = text.replace("↦", " maps to ").replace("⟼", " maps to ")
    text = text.replace("⅔", " do tihai ").replace("⅕", " ek bata paanch ")
    _sub_all = str.maketrans("₀₁₂₃₄₅₆₇₈₉ₐₑₕₖₗₘₙₚᵣₛₜᵤᵥₓ",
                             "0123456789aehklmnprstuvx")
    text = re.sub(r"([A-Z]{2,})([₀₁₂₃₄₅₆₇₈₉]+)",
                  lambda m: " ".join(m.group(1)) + " "
                  + m.group(2).translate(_sub_all) + " ", text)
    text = re.sub(r"([A-Za-z])([₀₁₂₃₄₅₆₇₈₉ₐₑₕₖₗₘₙₚᵣₛₜᵤᵥₓ]+)",
                  lambda m: m.group(1) + " "
                  + m.group(2).translate(_sub_all) + " ", text)
    text = text.translate(_sub_all)
    # Rs. rupees mein, aur tick/cross/taara/upar-neeche teer chinh
    # shabdon mein, warna professor inhe bina bole aage badh jata tha.
    text = re.sub(r"\bRs\.\s*(\d+(?:,\d+)*(?:\.\d+)?)", r"\1 rupees", text)
    text = text.replace("✓", " sahi ").replace("✔", " sahi ")
    text = text.replace("✗", " galat ").replace("✘", " galat ")
    text = text.replace("★", " star ").replace("↑", " upar ").replace("↓", " neeche ")
    # Section/paragraph/copyright jaise chinh aur Dept./Univ. jaise
    # sankshipt shabd bhi poore shabdon mein bolo.
    text = text.replace("§", " section ").replace("¶", " paragraph ")
    text = text.replace("©", " copyright ").replace("®", " registered ")
    text = text.replace("™", " trademark ").replace("⚠", " warning ")
    text = text.replace("☑", " sahi ").replace("☐", " khaali box ")
    text = text.replace("✅", " sahi ").replace("❌", " galat ")
    text = re.sub(r"\bDept\.", "Department", text)
    text = re.sub(r"\bUniv\.", "University", text)
    text = re.sub(r"\bGovt\.", "Government", text)
    text = re.sub(r"\bVol\.(?=\s*\d)", "Volume", text)
    text = re.sub(r"\bpp\.(?=\s*\d)", "pages", text)
    text = re.sub(r"\bet al\.", "aur saathi", text, flags=re.I)
    # Floor/ceiling, xor, composition, dot aur per-mille chinh, aur
    # mahino ke sankshipt naam bhi poore shabdon mein bolo.
    text = text.replace("⌊", " floor ").replace("⌋", " ")
    text = text.replace("⌈", " ceiling ").replace("⌉", " ")
    text = text.replace("⊕", " xor ").replace("⊗", " tensor ")
    text = text.replace("∘", " composition ").replace("·", " dot ")
    text = text.replace("∙", " dot ").replace("‰", " per thousand ")
    text = text.replace("≪", " bahut chhota hai ").replace("≫", " bahut bada hai ")
    text = text.replace("∛", " cube root ").replace("∜", " fourth root ")
    for abbr, word in (("Jan", "January"), ("Feb", "February"),
                       ("Mar", "March"), ("Apr", "April"),
                       ("Jun", "June"), ("Jul", "July"),
                       ("Aug", "August"), ("Sept", "September"),
                       ("Sep", "September"), ("Oct", "October"),
                       ("Nov", "November"), ("Dec", "December")):
        text = re.sub(r"\b" + abbr + r"\.(?=\s*\d)", word, text)
    # Tirchhe teer, aakriti chinh aur bache ganit chinh bhi shabdon
    # mein, warna professor inhe bina bole aage badh jata tha.
    text = text.replace("↗", " upar ").replace("↖", " upar ")
    text = text.replace("↘", " neeche ").replace("↙", " neeche ")
    text = text.replace("⟶", " se ").replace("⟵", " ulta disha mein ")
    text = text.replace("⇑", " upar ").replace("⇓", " neeche ")
    text = text.replace("●", " circle ").replace("○", " circle ")
    text = text.replace("◆", " diamond ").replace("■", " square ")
    text = text.replace("□", " square ").replace("△", " triangle ")
    text = text.replace("≢", " bilkul barabar nahi ")
    text = text.replace("≦", " chhota ya barabar ")
    text = text.replace("≧", " bada ya barabar ")
    text = text.replace("∄", " exists nahi karta ")
    text = text.replace("∓", " minus plus ").replace("⊖", " minus ")
    text = text.replace("⊙", " dot ")
    text = text.replace("⟨", " ").replace("⟩", " ")
    text = text.replace("⋯", " aur aage ").replace("⋮", " aur aage ")
    text = text.replace("⋱", " aur aage ")
    # Ch./Sr./Jr. jaise sankshipt shabd poore shabdon mein bolo.
    text = re.sub(r"\bCh\.(?=\s*\d)", "Chapter", text)
    text = re.sub(r"\bSr\.", "Senior", text)
    text = re.sub(r"\bJr\.", "Junior", text)
    text = re.sub(r"\bqty\.", "quantity", text, flags=re.I)
    text = re.sub(r"\bamt\.", "amount", text, flags=re.I)
    # Bina dot qty/amt ank se pehle bhi poore bolo (qty 5, amt 500).
    text = re.sub(r"\bqty(?=\s*\d)", "quantity", text, flags=re.I)
    text = re.sub(r"\bamt(?=\s*\d)", "amount", text, flags=re.I)
    text = re.sub(r"\btemp\.", "temperature", text, flags=re.I)
    text = re.sub(r"\bmax\.", "maximum", text, flags=re.I)
    text = re.sub(r"\bmin\.", "minimum", text, flags=re.I)
    # Bina dot max/min/avg/temp bhi poore bolo jab aage naap wala
    # shabd ya ank ho (max marks, avg score, temp 40); "5 min
    # baad" minute hai, isliye min ke aage sirf naap-shabd rakhe.
    _naap = (r"(?:marks|score|value|limit|age|height|weight|speed|"
             r"pressure|voltage|current|power|length|width|depth|"
             r"capacity|amount|price|rate|distance|number|count|"
             r"size|level|percentage|percent|total|sum|temperature|"
             r"temp|rainfall|marks?)")
    text = re.sub(r"\bmax(?=\s+(?:\d|" + _naap + r"\b))",
                  "maximum", text, flags=re.I)
    text = re.sub(r"\bmin(?=\s+" + _naap + r"\b)",
                  "minimum", text, flags=re.I)
    text = re.sub(r"\bavg(?=\s+(?:\d|" + _naap + r"\b))",
                  "average", text, flags=re.I)
    text = re.sub(r"\btemp(?=\s+(?:\d+|kitna|hai|badha|ghata|mein)\b)",
                  "temperature", text, flags=re.I)
    # Bina dot wt/bal ank se pehle, regd daftar se pehle aur contd
    # aage ke shabd se pehle bhi poore bolo.
    text = re.sub(r"\bwt(?=\s*\d)", "weight", text, flags=re.I)
    text = re.sub(r"\bbal(?=\s*\d)", "balance", text, flags=re.I)
    text = re.sub(r"\bregd(?=\s+(?:office|no|number|firm|company|"
                  r"address)\b)", "registered", text, flags=re.I)
    text = re.sub(r"\bcontd(?=\s+[a-z])", "continued", text,
                  flags=re.I)
    # Mahine ka dot wala sankshipt chhote shabd se pehle bhi poora
    # bolo (jan. mein, Dec. mein); naam wala Mar. Sharma nahi.
    for abbr, word in (("Jan", "January"), ("Feb", "February"),
                       ("Mar", "March"), ("Apr", "April"),
                       ("Jun", "June"), ("Jul", "July"),
                       ("Aug", "August"), ("Sept", "September"),
                       ("Sep", "September"), ("Oct", "October"),
                       ("Nov", "November"), ("Dec", "December")):
        text = re.sub(r"\b" + abbr + r"\.(?=\s+[a-z])", word, text,
                      flags=re.I)
    # Company wale sankshipt akele bhi poore bolo (Sharma Bros.,
    # ABC Ltd., XYZ Inc., Ram Co.); Pvt. Ltd. upar pehle banta hai.
    text = re.sub(r"\bbros\.", "brothers", text, flags=re.I)
    text = re.sub(r"\binc\.", "incorporated", text, flags=re.I)
    text = re.sub(r"\bltd\.", "limited", text, flags=re.I)
    text = re.sub(r"\b([A-Z][a-z]+)\s+co\.", r"\1 company", text)
    # Ank ke baad wali ikaiyaan poore shabdon mein: notes mein
    # 10 MB, 5 km, 30 min aam hain aur professor akshar bolta tha.
    for abbr, word in (("Gbps", "gigabits per second"),
                       ("Mbps", "megabits per second"),
                       ("Kbps", "kilobits per second"),
                       ("PB", "petabyte"), ("TB", "terabyte"),
                       ("GB", "gigabyte"), ("MB", "megabyte"),
                       ("KB", "kilobyte"), ("ms", "millisecond"),
                       ("km", "kilometre"), ("cm", "centimetre"),
                       ("mm", "millimetre"), ("kg", "kilogram"),
                       ("mg", "milligram"), ("ml", "millilitre"),
                       ("hrs", "hours"), ("hr", "hour"),
                       ("mins", "minutes"), ("min", "minutes"),
                       ("secs", "seconds"), ("sec", "seconds")):
        # Ikai ke baad wala sankshipt dot bhi khao jab aage chhota
        # shabd ho (5 kg. chawal), warna vaakya ka dot bacha rahe.
        # Ank se pehle akshar ho to subscript hai (upar wala
        # m1 m2 wala kaaran), ikai ki matra nahi.
        text = re.sub(r"(?<![A-Za-z])(\d)\s*" + abbr + r"\.(?=\s+[a-z])",
                      r"\1 " + word, text)
        text = re.sub(r"(?<![A-Za-z])(\d)\s*" + abbr + r"\b",
                      r"\1 " + word, text)
    # Bache Greek akshar, a.m./p.m., hafte ke din aur frequency/power
    # ikaiyaan bhi poore shabdon mein bolo, warna professor inhe
    # akshar-akshar bolta hai ya chhod deta hai.
    for symbol, word in (
        ("τ", "tau"), ("η", "eta"), ("κ", "kappa"), ("ν", "nu"),
        ("ξ", "xi"), ("ζ", "zeta"), ("ψ", "psi"), ("ω", "omega"),
        ("Σ", "sigma"), ("Π", "pi"), ("Θ", "theta"), ("Λ", "lambda"),
        ("Φ", "phi"), ("Ψ", "psi"),
    ):
        text = text.replace(symbol, " " + word + " ")
    text = text.replace("⅛", " ek bata aath ").replace("⅜", " teen bata aath ")
    text = text.replace("⅝", " paanch bata aath ").replace("⅞", " saat bata aath ")
    text = text.replace("⅙", " ek bata chhe ").replace("⅚", " paanch bata chhe ")
    text = re.sub(r"\ba\.m\.", "AM", text, flags=re.I)
    text = re.sub(r"\bp\.m\.", "PM", text, flags=re.I)
    for abbr, word in (("Mon", "Monday"), ("Tue", "Tuesday"),
                       ("Tues", "Tuesday"), ("Wed", "Wednesday"),
                       ("Thu", "Thursday"), ("Thur", "Thursday"),
                       ("Thurs", "Thursday"), ("Fri", "Friday"),
                       ("Sat", "Saturday"), ("Sun", "Sunday")):
        text = re.sub(r"\b" + abbr + r"\.(?=\s|,)", word, text)
    for abbr, word in (("GHz", "gigahertz"), ("MHz", "megahertz"),
                       ("kHz", "kilohertz"), ("Hz", "hertz"),
                       ("MW", "megawatt"), ("kW", "kilowatt"),
                       ("rpm", "rounds per minute"),
                       ("fps", "frames per second")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Number sets, bache Greek bade akshar, fractions aur kuch aur
    # ikaiyaan/sankshipt shabd bhi poore shabdon mein bolo, warna
    # professor inhe chhod deta hai ya akshar-akshar bolta hai.
    for symbol, word in (
        ("ℕ", "natural numbers"), ("ℤ", "integers"),
        ("ℚ", "rational numbers"), ("ℝ", "real numbers"),
        ("ℂ", "complex numbers"), ("ℵ", "aleph"),
        ("Α", "alpha"), ("Β", "beta"), ("Γ", "gamma"),
        ("Ε", "epsilon"), ("Ζ", "zeta"), ("Η", "eta"),
        ("Ι", "iota"), ("Κ", "kappa"), ("Μ", "mu"),
        ("Ν", "nu"), ("Ξ", "xi"), ("Ο", "omicron"),
        ("Ρ", "rho"), ("Τ", "tau"), ("Υ", "upsilon"),
        ("Χ", "chi"), ("ℓ", "l"), ("ℏ", "h bar"),
    ):
        text = text.replace(symbol, " " + word + " ")
    text = text.replace("⅖", " do bata paanch ")
    text = text.replace("⅗", " teen bata paanch ")
    text = text.replace("⅘", " chaar bata paanch ")
    text = text.replace("⅐", " ek bata saat ")
    text = text.replace("⅑", " ek bata nau ")
    text = text.replace("⅒", " ek bata das ")
    text = text.replace("∁", " complement ")
    text = text.replace("⊄", " subset nahi hai ")
    text = text.replace("⊅", " superset nahi hai ")
    text = text.replace("⋂", " intersection ").replace("⋃", " union ")
    text = text.replace("∦", " parallel nahi hai ")
    for abbr, word in (("GW", "gigawatt"), ("mW", "milliwatt"),
                       ("kV", "kilovolt"), ("mV", "millivolt"),
                       ("mA", "milliampere"), ("kPa", "kilopascal"),
                       ("Pa", "pascal"), ("kcal", "kilocalorie"),
                       ("cal", "calorie"), ("dB", "decibel")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    text = re.sub(r"\bviz\.", "matlab", text, flags=re.I)
    text = re.sub(r"\bcf\.", "compare karo", text, flags=re.I)
    text = re.sub(r"\besp\.", "khaas taur par", text, flags=re.I)
    text = re.sub(r"\bw\.r\.t\.", "ke hisaab se", text, flags=re.I)
    # Equilibrium/teer, logic turnstile, paribhasha chinh aur micro
    # ikaiyaan bhi shabdon mein bolo. Ye µ wale replace se pehle
    # chale, warna 5 µs "5 micro s" ban kar toot jata hai.
    text = text.replace("⇌", " barabar aur ulta bhi ")
    text = text.replace("⇋", " barabar aur ulta bhi ")
    text = text.replace("↭", " barabar aur ulta bhi ")
    text = text.replace("↮", " barabar nahi hai ")
    text = text.replace("⊢", " sabit karta hai ")
    text = text.replace("⊣", " se sabit hota hai ")
    text = text.replace("⊨", " santusht karta hai ")
    text = text.replace("⊤", " hamesha sahi ").replace("⋀", " and ")
    text = text.replace("⋁", " or ").replace("⋄", " diamond ")
    text = text.replace("≔", " paribhasha se barabar ")
    text = text.replace("≜", " paribhasha se barabar ")
    text = text.replace("⩽", " chhota ya barabar ")
    text = text.replace("⩾", " bada ya barabar ")
    text = text.replace("⪯", " pehle ya barabar ")
    text = text.replace("⪰", " baad ya barabar ")
    text = text.replace("⊏", " subset ").replace("⊐", " superset ")
    text = re.sub(r"\bthm\.", "theorem", text, flags=re.I)
    text = re.sub(r"\blem\.", "lemma", text, flags=re.I)
    text = re.sub(r"\bcor\.", "corollary", text, flags=re.I)
    text = re.sub(r"\bdefn\.", "definition", text, flags=re.I)
    text = re.sub(r"\bsoln\.", "solution", text, flags=re.I)
    # Bracket wale academic roop bhi poore bolo: Eq. (2.3) ka
    # "Eq." aur Ref. [3] ka "Ref." vaise ke vaise bachte the
    # (ank seedha baad mein ho tabhi upar wale niyam chalte the),
    # Figs. [3] bhi. Bracket samet badlo taaki sirf number bole.
    # Def./Sol. (ank/bracket/colon se pehle), exer./sect./rem.
    # ank se pehle, aur thms./lems./cors./props./defs./rems.
    # bahuvachan bhi poore shabdon mein bolo. Bina dot wala
    # ref/eq/sol/def variable aur Ref. No. wala roop (upar
    # Reference Number ban chuka) nahi phanste.
    text = re.sub(r"\beqs\.\s*\(\s*([\d.,\s-]+)\)",
                  r"equations \1", text, flags=re.I)
    text = re.sub(r"\beq\.\s*\(\s*([\d.]+)\)",
                  r"equation \1", text, flags=re.I)
    text = re.sub(r"\brefs\.\s*\[([^\]]+)\]",
                  r"references \1", text, flags=re.I)
    text = re.sub(r"\bref\.\s*\[([^\]]+)\]",
                  r"reference \1", text, flags=re.I)
    text = re.sub(r"\bfigs\.\s*\[([^\]]+)\]",
                  r"figures \1", text, flags=re.I)
    for abbr, word in (("thms", "theorems"), ("lems", "lemmas"),
                       ("cors", "corollaries"),
                       ("props", "propositions"),
                       ("defs", "definitions"), ("rems", "remarks")):
        text = re.sub(r"\b" + abbr + r"\.(?=\s*[\d(\[])",
                      word, text, flags=re.I)
    text = re.sub(r"\bdef\.(?=\s*[\d(\[:])", "definition", text,
                  flags=re.I)
    text = re.sub(r"\bsol\.(?=\s*[\d(\[:])", "solution", text,
                  flags=re.I)
    text = re.sub(r"\bexer\.(?=\s*\d)", "exercise", text, flags=re.I)
    text = re.sub(r"\bsect\.(?=\s*\d)", "section", text, flags=re.I)
    text = re.sub(r"\brem\.(?=\s*\d)", "remark", text, flags=re.I)
    text = re.sub(r"\b[Ss]ec\.(?=\s*\d)", "section", text)
    text = re.sub(r"\bref\.(?=\s*\d)", "reference", text, flags=re.I)
    for abbr, word in (("µF", "microfarad"), ("µA", "microampere"),
                       ("µs", "microsecond"), ("µm", "micrometre"),
                       ("µL", "microlitre"), ("nF", "nanofarad"),
                       ("pF", "picofarad")):
        text = re.sub(r"(?<![A-Za-z])(?:(\d)\s*)?" +
                      re.escape(abbr) + r"\b",
                      lambda m, w=word: (m.group(1) + " "
                                          if m.group(1) else "")
                      + w, text)
    # Ω upar Greek list mein "omega" ban chuka hai; ank ke baad
    # k omega matlab kilohm hai, akela omega waisa hi rahe.
    text = re.sub(r"(\d)\s*k omega\b", r"\1 kilohm", text)
    # DBMS join chinh, prime, diameter/right-angle aur bache chinh
    # bhi shabdon mein bolo, warna professor inhe chhod deta hai.
    text = text.replace("⋈", " join ").replace("⋉", " semi join ")
    text = text.replace("⋊", " semi join ")
    text = text.replace("≺", " pehle aata hai ")
    text = text.replace("≻", " baad mein aata hai ")
    text = text.replace("≼", " pehle ya barabar ")
    text = text.replace("≽", " baad ya barabar ")
    text = text.replace("⊑", " subset ya barabar ")
    text = text.replace("⊒", " superset ya barabar ")
    text = text.replace("′", " prime ").replace("″", " double prime ")
    text = text.replace("‴", " triple prime ")
    # ASCII prime ka niyam hi nahi tha: f'(x) / f''(x) / y' mein
    # apostrophe vaise ka vaisa bachta tha, professor derivative
    # bolta hi nahi tha. Sirf ek-akshar base (f, y, A, x1), band
    # bracket (f+g)' ya jaane-maane function naam (sin') ke baad
    # wala prime badlo, aur prime ke baad bracket/space/viraam
    # ho. don't / can't / O'Brien mein prime ke baad akshar hai,
    # students' / class' mein base lamba shabd hai, 'x' quote
    # mein akshar se pehle quote hai aur 5'6" mein base ank hai —
    # ye sab nahi phanste.
    for _marks, _word in (("''''", "four prime"),
                          ("'''", "triple prime"),
                          ("''", "double prime"),
                          ("'", "prime")):
        _pat = _marks.replace("'", "['’]")
        text = re.sub(
            r"(?<![\w'’])"
            r"([A-Za-z]\d?|sin|cos|tan|cot|sec|cosec|log|ln|exp)"
            + _pat + r"(?=[\s(,.;:!?\]]|$)",
            r"\1 " + _word + " ", text)
        text = re.sub(r"(\))" + _pat + r"(?=[\s(,.;:!?\]]|$)",
                      r"\1 " + _word + " ", text)
    # Prime ke baad bracket vaise ka vaisa bachta tha:
    # f'(x) "f prime (x)", sin'(x), (f+g)'(x) — jabki saade
    # f(x) upar "f of x" banta hai. Prime ke turant baad wale
    # chhote bracket ko "of" mein badlo; coordinate (2,3)
    # prime ke baad nahi aata, wo nahi phansta.
    text = re.sub(r"\b((?:four|triple|double) prime|prime)\s*"
                  r"\(([A-Za-z0-9][A-Za-z0-9 ]{0,12})\)",
                  r"\1 of \2", text)
    text = text.replace("⌀", " diameter ").replace("∟", " right angle ")
    text = text.replace("⊿", " triangle ").replace("▭", " rectangle ")
    text = text.replace("µ", " micro ").replace("Å", " angstrom ")
    text = text.replace("⅟", " ek bata ")
    text = re.sub(r"\bN\.B\.", "note karo", text)
    text = re.sub(r"\bP\.S\.", "postscript", text)
    text = re.sub(r"\bibid\.", "wahi source", text, flags=re.I)
    text = re.sub(r"\bq\.v\.", "dekho", text, flags=re.I)
    text = re.sub(r"\battn\.", "attention", text, flags=re.I)
    for abbr, word in (("mol", "mole"), ("ha", "hectare"),
                       ("ft", "feet"), ("yd", "yard"),
                       ("oz", "ounce"), ("lbs", "pounds"),
                       ("lb", "pound"), ("gal", "gallon")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache chinh (contains, ratio, dagger, ohm/kelvin) aur ank ke
    # baad wali kuch aur ikaiyaan/sankshipt shabd bhi shabdon mein.
    text = text.replace("∋", " contains ").replace("∌", " contains nahi karta ")
    text = text.replace("≃", " lagbhag barabar ")
    text = text.replace("≄", " lagbhag barabar nahi ")
    text = text.replace("∕", " by ").replace("∗", " star ")
    text = text.replace("⋆", " star ").replace("◦", " composition ")
    text = text.replace("†", " dagger ").replace("‡", " double dagger ")
    text = text.replace("∶", " ratio ").replace("∷", " proportion ")
    text = text.replace("№", " number ").replace("℀", " account ")
    text = text.replace("Ω", " ohm ").replace("℧", " mho ")
    text = text.replace("K", " kelvin ").replace("℮", " estimated ")
    text = re.sub(r"\bavg\.", "average", text, flags=re.I)
    text = re.sub(r"\bstd\.", "standard", text, flags=re.I)
    text = re.sub(r"\beq\.(?=\s*\d)", "equation", text, flags=re.I)
    text = re.sub(r"\bans\.", "answer", text, flags=re.I)
    text = re.sub(r"\bw by o\b", "without", text, flags=re.I)  # w/o, slash pehle badla
    for abbr, word in (("kWh", "kilowatt hour"), ("Wh", "watt hour"),
                       ("mAh", "milliampere hour"), ("Ah", "ampere hour"),
                       ("nm", "nanometre"), ("pm", "picometre"),
                       ("atm", "atmosphere"), ("psi", "pounds per square inch"),
                       ("mph", "miles per hour"), ("L", "litre")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Lambe teer, disha chinh aur bache aakriti chinh bhi shabdon
    # mein bolo, warna professor inhe bina bole aage badh jata tha.
    text = text.replace("⟹", " implies ").replace("⟸", " implied by ")
    text = text.replace("⟺", " if and only if ")
    text = text.replace("⤴", " upar ").replace("⤵", " neeche ")
    text = text.replace("↩", " wapas ").replace("↪", " aage ")
    text = text.replace("⬆", " upar ").replace("⬇", " neeche ")
    text = text.replace("⬅", " baayein ").replace("➡", " daayein ")
    text = text.replace("◀", " baayein ").replace("▶", " daayein ")
    text = text.replace("▲", " upar ").replace("▼", " neeche ")
    text = text.replace("⊔", " union ").replace("⊓", " intersection ")
    text = text.replace("⊟", " minus ").replace("⊠", " guna ")
    text = text.replace("⊡", " dot ").replace("⋔", " join ")
    text = text.replace("≍", " barabar ").replace("≎", " lagbhag barabar ")
    text = text.replace("≏", " lagbhag barabar ")
    text = text.replace("≐", " lagbhag barabar ")
    text = text.replace("≑", " lagbhag barabar ")
    text = re.sub(r"\bTab\.(?=\s*\d)", "Table", text)
    text = re.sub(r"\bPg\.(?=\s*\d)", "Page", text)
    text = re.sub(r"\bChap\.(?=\s*\d)", "Chapter", text)
    text = re.sub(r"\bPara\.(?=\s*\d)", "Paragraph", text)
    text = re.sub(r"\bEx\.(?=\s*\d)", "Example", text)
    text = re.sub(r"\bQ\.(?=\s*\d)", "Question", text)
    text = re.sub(r"\bAve\.", "Avenue", text)
    text = re.sub(r"\bBlvd\.", "Boulevard", text)
    # Class/Section/Grade 10A mein A section-akshar hai,
    # ampere nahi ("Class 10 ampere" banta tha). Ikai loop
    # se pehle us akshar ko placeholder mein chhupao,
    # loop ke baad wapas rakho. 10A fuse/current nahi
    # phansta — wahan pehle Class jaisa shabd nahi hai.
    text = re.sub(
        r"\b(Class|Section|Grade|Division|Group|Batch|Room|"
        r"Standard|Std)\s+(\d+)([A-Z])\b",
        lambda m: (m.group(1) + " " + m.group(2) + " "
                   + chr(0xE000 + ord(m.group(3)) - 65)),
        text, flags=re.I)
    # Ank ke baad wali bachi ikaiyaan (joule, newton, watt, volt,
    # ampere, gram, metre, second) bhi poore shabdon mein bolo.
    for abbr, word in (("kJ", "kilojoule"), ("MJ", "megajoule"),
                       ("J", "joule"), ("kN", "kilonewton"),
                       ("N", "newton"), ("W", "watt"),
                       ("V", "volt"), ("A", "ampere"),
                       ("F", "farad"), ("H", "henry"),
                       ("T", "tesla"), ("K", "kelvin"),
                       ("ns", "nanosecond"), ("ps", "picosecond"),
                       ("g", "gram"), ("t", "tonne"),
                       ("m", "metre"), ("s", "second")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bachi ikaiyaan: 5 C "5 C" (coulomb gayab), 2h/5 h hour
    # nahi, 5 wk, 10 kohm/Mohm, 100 vh/vw, 12 pt vaise ke vaise
    # bachte the. C sirf ank ke baad coulomb hai; tapman wala
    # sandarbh (25 C tapman) degree Celsius, aur Class/Section
    # 5 C wala section-akshar nahi phansta.
    text = re.sub(r"(\d)\s*C\b(?=\s+(?:tapman|temperature|"
                  r"garmi|thand)\b)",
                  r"\1 degree Celsius", text, flags=re.I)
    text = re.sub(r"((?:tapman|temperature)\s+\d+)\s*C\b",
                  r"\1 degree Celsius", text, flags=re.I)
    # C ke baad space+ank ho to woh combination hai
    # (5C2 upar "5 C 2" ban chuka hai), coulomb nahi;
    # bina ank wala 5 C / charge 5C coulomb hi raha.
    text = re.sub(r"(?<!Class )(?<!class )(?<!Section )"
                  r"(?<!section )(\d)\s*C\b(?!\s+\d)",
                  r"\1 coulomb", text)
    for abbr, word in (("kohm", "kilo ohm"), ("Mohm", "mega ohm"),
                       ("wk", "weeks"), ("vh", "viewport height"),
                       ("vw", "viewport width"),
                       ("vmin", "viewport minimum"),
                       ("vmax", "viewport maximum"),
                       ("pt", "point"), ("h", "hour")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Class/Section wala chhupaya section-akshar wapas rakho.
    text = re.sub(r"[\ue000-\ue019]",
                  lambda m: chr(ord(m.group(0)) - 0xE000 + 65),
                  text)
    # Coefficient chipka bachta tha: 2y + 3x "2y plus 3x",
    # 3xy/2ab/2.5x bhi chipke — professor ek shabd ki tarah
    # bolta tha. Ikaiyaan upar poori ban chuki hain (5m
    # metre, 10kg kilogram, 2h hour), isliye ab ank ke
    # chipke bache 1-2 chhote akshar algebra coefficient
    # hain: "2 y plus 3 x", "3 x y". Bade akshar (2BHK,
    # 4G, 5G) aur ordinal/am-pm (upar ban chuke) nahi
    # phanste.
    text = re.sub(
        r"\b(\d+(?:\.\d+)?)([a-z]{1,2})\b",
        lambda m: (m.group(1) + " "
                   + " ".join(m.group(2))),
        text)
    # km/h aur m/s mein slash pehle "by" ban chuka hai; raftaar ko
    # "per hour/per second" bolo, "by h/by s" nahi. Shabd-seema
    # zaroori hai: bina uske km/hr "hourr" aur m/sec "secondec"
    # ban jata tha, kyunki hr/sec pehle hour/second ban chuke hote
    # hain aur purana replace unke pehle akshar par chipak jata tha.
    text = re.sub(r"\bkilometres? by (?:h|hr|hour)\b",
                  "kilometres per hour", text)
    text = re.sub(r"\bmetres? by s square\b",
                  "metres per second square", text)
    text = re.sub(r"\bmetres? by (?:s|sec|second)\b",
                  "metres per second", text)
    # Bina ank wala m/s "m by s" bachta tha (m sirf ank ke baad
    # metre banta hai); raftaar ki ikai poori bolo.
    text = re.sub(r"\bm by s square\b",
                  "metres per second square", text)
    text = re.sub(r"\bm by (?:s|sec|second)\b",
                  "metres per second", text)
    # Keyboard chinh, bache ganit chinh aur do-tarfa teer bhi
    # shabdon mein bolo, warna professor inhe bina bole aage
    # badh jata tha.
    text = text.replace("⌘", " command ").replace("⌥", " option ")
    text = text.replace("⇧", " shift ").replace("⏎", " enter ")
    text = text.replace("⌫", " delete ").replace("␣", " space ")
    text = text.replace("⨁", " xor ").replace("⨂", " tensor ")
    text = text.replace("≶", " chhota ya bada hai ")
    text = text.replace("≷", " bada ya chhota hai ")
    text = text.replace("⋘", " bahut chhota hai ")
    text = text.replace("⋙", " bahut bada hai ")
    text = text.replace("≉", " lagbhag barabar nahi ")
    text = text.replace("≊", " lagbhag barabar ")
    text = text.replace("≌", " congruent ")
    text = text.replace("⇆", " aur ulta bhi ").replace("⇅", " upar neeche ")
    text = text.replace("⬌", " aur ")
    text = re.sub(r"\bRd\.", "Road", text)
    text = re.sub(r"\bDist\.", "District", text)
    text = re.sub(r"\bEst\.(?=\s*\d)", "Established", text)
    text = re.sub(r"\bPvt\.", "Private", text)
    text = re.sub(r"\bLtd\.", "Limited", text)
    text = re.sub(r"\bInc\.", "Incorporated", text)
    text = re.sub(r"\bCorp\.", "Corporation", text)
    text = re.sub(r"\bInst\.", "Institute", text)
    text = re.sub(r"\bBldg\.", "Building", text)
    # Ank ke baad wali bachi ikaiyaan (electron volt, horsepower,
    # pixel, dpi) bhi poore shabdon mein bolo.
    for abbr, word in (("GeV", "giga electron volt"),
                       ("MeV", "mega electron volt"),
                       ("keV", "kilo electron volt"),
                       ("eV", "electron volt"),
                       ("hp", "horsepower"), ("dpi", "dots per inch"),
                       ("ppi", "pixels per inch"), ("px", "pixel"),
                       ("Bq", "becquerel"), ("Gy", "gray"),
                       ("Sv", "sievert"), ("lm", "lumen"),
                       ("lx", "lux")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache ganit chinh, upadhi sankshipt shabd aur khagol/prakash
    # ikaiyaan bhi shabdon mein bolo, warna professor inhe bina
    # bole aage badh jata tha.
    text = text.replace("⨯", " guna ").replace("⨰", " guna ")
    text = text.replace("∺", " proportion ").replace("∻", " lagbhag ")
    text = text.replace("≬", " beech mein hai ")
    text = text.replace("⪅", " lagbhag chhota ya barabar ")
    text = text.replace("⪆", " lagbhag bada ya barabar ")
    text = text.replace("⟂", " perpendicular ")
    text = text.replace("⟃", " superset ").replace("⟄", " subset ")
    text = text.replace("⦀", " teen guna ")
    text = text.replace("☎", " phone ").replace("✉", " email ")
    text = text.replace("⌂", " home ").replace("⏰", " samay ")
    text = re.sub(r"\bSmt\.", "Shrimati", text)
    text = re.sub(r"\bShri\.", "Shri", text)
    text = re.sub(r"\bGen\.", "General", text)
    text = re.sub(r"\bCol\.", "Colonel", text)
    text = re.sub(r"\bCapt\.", "Captain", text)
    text = re.sub(r"\bLt\.", "Lieutenant", text)
    text = re.sub(r"\bRev\.", "Reverend", text)
    text = re.sub(r"\bHon\.", "Honourable", text)
    text = re.sub(r"\bAsst\.", "Assistant", text)
    text = re.sub(r"\bSupt\.", "Superintendent", text)
    text = re.sub(r"\bSecy\.", "Secretary", text)
    for abbr, word in (("cd", "candela"), ("sr", "steradian"),
                       ("rad", "radian"), ("Da", "dalton"),
                       ("kn", "knot"), ("nmi", "nautical mile"),
                       ("au", "astronomical unit"), ("pc", "parsec"),
                       ("ly", "light year")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache chhote Greek akshar, kon/normal-subgroup chinh aur
    # sangathan wale sankshipt shabd bhi poore shabdon mein bolo.
    for symbol, word in (
        ("ι", "iota"), ("ο", "omicron"), ("υ", "upsilon"),
        ("χ", "chi"), ("ϑ", "theta"), ("ϕ", "phi"), ("ϖ", "pi"),
    ):
        text = text.replace(symbol, " " + word + " ")
    text = text.replace("∡", " measured angle ")
    text = text.replace("∢", " spherical angle ")
    text = text.replace("⊾", " right angle ")
    text = text.replace("⋕", " barabar aur parallel ")
    text = text.replace("≂", " lagbhag barabar ")
    text = text.replace("≟", " barabar hai kya ")
    text = text.replace("⪇", " chhota ya lagbhag barabar ")
    text = text.replace("⪈", " bada ya lagbhag barabar ")
    text = text.replace("⊀", " pehle nahi aata ")
    text = text.replace("⊁", " baad mein nahi aata ")
    text = text.replace("⋠", " pehle ya barabar nahi ")
    text = text.replace("⋡", " baad ya barabar nahi ")
    text = text.replace("⊴", " normal subgroup ")
    text = text.replace("⊵", " normal supergroup ")
    text = text.replace("⋪", " normal subgroup nahi ")
    text = text.replace("⋫", " normal supergroup nahi ")
    text = re.sub(r"\bBros\.", "Brothers", text)
    text = re.sub(r"\bCo\.", "Company", text)
    text = re.sub(r"\bMfg\.", "Manufacturing", text)
    text = re.sub(r"\bAssn\.", "Association", text)
    text = re.sub(r"\bSoc\.", "Society", text)
    text = re.sub(r"\bMt\.(?=\s+[A-Z])", "Mount", text)
    for abbr, word in (("BTU", "British thermal unit"),
                       ("cc", "cubic centimetre"),
                       ("mpg", "miles per gallon")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache logic/set chinh, samay/mousam chinh aur granth wale
    # sankshipt shabd bhi poore shabdon mein bolo.
    text = text.replace("⊻", " xor ").replace("⊼", " nand ")
    text = text.replace("⊽", " nor ")
    text = text.replace("⋎", " or ").replace("⋏", " and ")
    text = text.replace("⨃", " union ").replace("⨄", " union ")
    text = text.replace("∔", " plus ").replace("≭", " barabar nahi hai ")
    text = text.replace("≮", " chhota nahi hai ")
    text = text.replace("≯", " bada nahi hai ")
    text = text.replace("⪉", " lagbhag chhota hai ")
    text = text.replace("⪊", " lagbhag bada hai ")
    text = text.replace("⟦", " ").replace("⟧", " ")
    text = text.replace("⏳", " samay ").replace("⌛", " samay ")
    text = text.replace("⏱", " samay ").replace("⚡", " bijli ")
    text = text.replace("✈", " hawai jahaz ").replace("☀", " sooraj ")
    text = text.replace("☁", " badal ").replace("❄", " barf ")
    text = re.sub(r"\bEd\.(?=\s*\d)", "Edition", text)
    text = re.sub(r"\bPt\.(?=\s*\d)", "Part", text)
    text = re.sub(r"\bBk\.(?=\s*\d)", "Book", text)
    text = re.sub(r"\bArt\.(?=\s*\d)", "Article", text)
    text = re.sub(r"\bCl\.(?=\s*\d)", "Clause", text)
    for abbr, word in (("MWh", "megawatt hour"),
                       ("GWh", "gigawatt hour"),
                       ("TWh", "terawatt hour"),
                       ("kVA", "kilovolt ampere"),
                       ("VA", "volt ampere"),
                       ("dBm", "decibel milliwatt"),
                       ("ppm", "parts per million"),
                       ("ppb", "parts per billion"),
                       ("kL", "kilolitre"), ("dL", "decilitre")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache integral/set chinh, pad wale sankshipt shabd aur
    # frequency/inductance ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⨀", " dot ").replace("⨅", " intersection ")
    text = text.replace("⨆", " union ").replace("⨉", " guna ")
    text = text.replace("⨊", " sum integral ")
    text = text.replace("⨋", " integral ").replace("⨌", " integral ")
    text = text.replace("⨍", " integral ").replace("⨎", " integral ")
    text = text.replace("⨏", " integral ").replace("⨐", " integral ")
    text = text.replace("⪪", " bada hai ").replace("⪫", " chhota hai ")
    text = text.replace("⪬", " bada ya barabar ")
    text = text.replace("⪭", " chhota ya barabar ")
    text = text.replace("⧫", " diamond ").replace("⫽", " parallel ")
    text = text.replace("⟮", " ").replace("⟯", " ")
    text = text.replace("⦃", " ").replace("⦄", " ")
    text = re.sub(r"\bDy\.", "Deputy", text)
    text = re.sub(r"\bAddl\.", "Additional", text)
    text = re.sub(r"\bJt\.", "Joint", text)
    text = re.sub(r"\bAsstt\.", "Assistant", text)
    text = re.sub(r"\bSupdt\.", "Superintendent", text)
    text = re.sub(r"\bMessrs\.", "Messieurs", text)
    for abbr, word in (("THz", "terahertz"), ("PHz", "petahertz"),
                       ("mH", "millihenry"), ("nH", "nanohenry")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # µ upar "micro" ban chuka hai; ank ke baad micro H matlab
    # microhenry hai, akela micro waisa hi rahe.
    text = re.sub(r"(\d)\s*micro H\b", r"\1 microhenry", text)
    # Bache sambandh chinh, sarkari/sena pad sankshipt shabd aur
    # data-rate ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⫪", " chhota hai ").replace("⫫", " bada hai ")
    text = text.replace("⫬", " chhota ya barabar ")
    text = text.replace("⫭", " bada ya barabar ")
    text = text.replace("⫮", " chhota nahi hai ")
    text = text.replace("⫯", " bada nahi hai ")
    text = text.replace("⫰", " chhota ya barabar nahi ")
    text = text.replace("⫱", " bada ya barabar nahi ")
    text = text.replace("⫲", " chhota hai ").replace("⫳", " bada hai ")
    text = text.replace("⫴", " chhota ya barabar ")
    text = text.replace("⫵", " bada ya barabar ")
    text = text.replace("⫶", " chhota nahi hai ")
    text = text.replace("⫷", " bada nahi hai ")
    text = text.replace("⫸", " chhota ya barabar nahi ")
    text = text.replace("⫹", " bada ya barabar nahi ")
    text = text.replace("⫺", " pehle aata hai ")
    text = text.replace("⫻", " baad mein aata hai ")
    text = text.replace("⫼", " barabar nahi hai ")
    text = text.replace("⫾", " chhota ya barabar ")
    text = text.replace("⫿", " bada ya barabar ")
    text = re.sub(r"\bDeptt\.", "Department", text)
    text = re.sub(r"\bSectt\.", "Secretariat", text)
    text = re.sub(r"\bAmb\.", "Ambassador", text)
    text = re.sub(r"\bSgt\.", "Sergeant", text)
    text = re.sub(r"\bMaj\.", "Major", text)
    text = re.sub(r"\bBrig\.", "Brigadier", text)
    text = re.sub(r"\bAdm\.", "Admiral", text)
    text = re.sub(r"\bCmdr\.", "Commander", text)
    for abbr, word in (("Tbps", "terabits per second"),
                       ("GBps", "gigabytes per second"),
                       ("MBps", "megabytes per second"),
                       ("rps", "revolutions per second"),
                       ("cps", "cycles per second")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache subset/superset chinh, police/sena pad sankshipt shabd aur
    # purani CGS ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⫀", " superset ").replace("⫁", " subset ")
    text = text.replace("⫂", " superset ").replace("⫃", " subset ya barabar ")
    text = text.replace("⫄", " superset ya barabar ")
    text = text.replace("⫅", " subset ya barabar ")
    text = text.replace("⫆", " superset ya barabar ")
    text = text.replace("⫇", " subset ").replace("⫈", " superset ")
    text = text.replace("⫉", " subset ")
    text = re.sub(r"\bInsp\.", "Inspector", text)
    text = re.sub(r"\bConst\.", "Constable", text)
    text = re.sub(r"\bHav\.", "Havildar", text)
    text = re.sub(r"\bNk\.", "Naik", text)
    for abbr, word in (("erg", "erg"), ("dyn", "dyne"),
                       ("Oe", "oersted"), ("Mx", "maxwell"),
                       ("Gb", "gilbert")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache subset/superset chinh, granth ke bahuvachan sankshipt
    # shabd aur dabav ki ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⫊", " superset lagbhag barabar ")
    text = text.replace("⫋", " subset barabar nahi ")
    text = text.replace("⫌", " superset barabar nahi ")
    text = text.replace("⫍", " box ").replace("⫎", " box ")
    text = text.replace("⫏", " closed subset ")
    text = text.replace("⫐", " closed superset ")
    text = text.replace("⫑", " closed subset ya barabar ")
    text = text.replace("⫒", " closed superset ya barabar ")
    text = re.sub(r"\bFigs\.(?=\s*\d)", "Figures", text)
    text = re.sub(r"\bEqs\.(?=\s*\d)", "Equations", text)
    text = re.sub(r"\bRefs\.(?=\s*\d)", "References", text)
    text = re.sub(r"\bVols\.(?=\s*\d)", "Volumes", text)
    for abbr, word in (("mmHg", "millimetre of mercury"),
                       ("inHg", "inch of mercury"),
                       ("mbar", "millibar"), ("torr", "torr"),
                       ("bar", "bar")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache box/subset chinh, aam jagah wale sankshipt shabd aur
    # dabav ki bachi ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⫓", " superset ").replace("⫔", " subset ")
    text = text.replace("⫕", " subset ").replace("⫖", " superset ")
    text = text.replace("⫗", " subset ").replace("⫘", " superset ")
    text = text.replace("⫙", " element ").replace("⫚", " element ")
    text = text.replace("⫛", " transversal ").replace("⫝̸", " fork ")
    text = text.replace("⫝", " fork ")
    text = re.sub(r"\bDistt\.", "District", text)
    text = re.sub(r"\bP\.O\.", "Post Office", text)
    text = re.sub(r"\bRly\.", "Railway", text)
    text = re.sub(r"\bStn\.", "Station", text)
    for abbr, word in (("hPa", "hectopascal"), ("kbar", "kilobar"),
                       ("cmHg", "centimetre of mercury"),
                       ("ftlb", "foot pound")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache tack/turnstile chinh, jagah wale sankshipt shabd aur
    # dabav/chumbak ki bachi ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⫞", " tack ").replace("⫟", " tack ")
    text = text.replace("⫠", " tack ").replace("⫡", " perpendicular ")
    text = text.replace("⫢", " turnstile ").replace("⫣", " turnstile ")
    text = text.replace("⫤", " turnstile ").replace("⫥", " turnstile ")
    text = text.replace("⫦", " dash ").replace("⫧", " tack ")
    text = text.replace("⫨", " tack ").replace("⫩", " tack ")
    text = re.sub(r"\bTehs\.", "Tehsil", text)
    text = re.sub(r"\bVill\.", "Village", text)
    text = re.sub(r"\bCantt\.", "Cantonment", text)
    for abbr, word in (("GPa", "gigapascal"), ("MPa", "megapascal"),
                       ("inH2O", "inch of water"),
                       ("cmH2O", "centimetre of water"),
                       ("Wb", "weber"), ("dpt", "dioptre")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache supplemental teer chinh, jagah/sangathan wale sankshipt
    # shabd aur vikiran ki bachi ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⬀", " upar baayein ").replace("⬁", " upar daayein ")
    text = text.replace("⬂", " neeche daayein ").replace("⬃", " neeche baayein ")
    text = text.replace("⬄", " baayein daayein ")
    text = text.replace("⬈", " upar daayein ").replace("⬉", " upar baayein ")
    text = text.replace("⬊", " neeche baayein ").replace("⬋", " neeche daayein ")
    text = text.replace("⬍", " upar neeche ")
    text = re.sub(r"\bSq\.", "Square", text)
    text = re.sub(r"\bHwy\.", "Highway", text)
    text = re.sub(r"\bIntl\.", "International", text)
    text = re.sub(r"\bNatl\.", "National", text)
    for abbr, word in (("mSv", "millisievert"), ("µSv", "microsievert"),
                       ("kGy", "kilogray"), ("mGy", "milligray"),
                       ("kBq", "kilobecquerel"), ("MBq", "megabecquerel")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # µ pehle "micro" ban chuka hota hai, isliye µSv alag se pakdo.
    text = re.sub(r"(\d)\s*micro\s*Sv\b", r"\1 microsievert", text)
    # Bache supplemental teer/aakriti chinh, jagah wale sankshipt
    # shabd aur vikiran ki bachi ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⬎", " upar daayein ").replace("⬏", " upar baayein ")
    text = text.replace("⬐", " neeche baayein ").replace("⬑", " neeche daayein ")
    text = text.replace("⬒", " varg ").replace("⬓", " varg ")
    text = text.replace("⬔", " varg ").replace("⬕", " varg ")
    text = text.replace("⬖", " heera ").replace("⬗", " heera ")
    text = text.replace("⬘", " heera ").replace("⬙", " heera ")
    text = text.replace("⬚", " bindu wala varg ")
    text = text.replace("⬛", " kala varg ").replace("⬜", " safed varg ")
    text = re.sub(r"\bMoh\.", "Mohalla", text)
    text = re.sub(r"\bNgr\.", "Nagar", text)
    text = re.sub(r"\bExtn\.", "Extension", text)
    for abbr, word in (("GBq", "gigabecquerel"), ("TBq", "terabecquerel"),
                       ("mCi", "millicurie"), ("nSv", "nanosievert")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache gole/heera aakriti chinh, pate ke sankshipt shabd aur
    # vikiran ki aur ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⬤", " kala gola ").replace("⬥", " heera ")
    text = text.replace("⬦", " safed heera ").replace("⬧", " heera ")
    text = text.replace("⬨", " heera ").replace("⬩", " heera ")
    text = text.replace("⬪", " chhota varg ").replace("⬫", " chhota varg ")
    text = text.replace("⬬", " aayat ").replace("⬭", " andakar ")
    text = text.replace("⬮", " andakar ").replace("⬯", " gola ")
    text = re.sub(r"\bBlk\.", "Block", text)
    # No. ank se pehle upar "Number" ban chuka hota hai.
    text = re.sub(r"\bH\.(?:No\.|Number)\b", "House Number", text)
    text = re.sub(r"\bFlr\.", "Floor", text)
    for abbr, word in (("pCi", "picocurie"), ("mrem", "millirem"),
                       ("nGy", "nanogray"), ("pGy", "picogray")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # µ pehle "micro" ban chuka hota hai, isliye µCi/µGy alag pakdo.
    text = re.sub(r"(\d)\s*micro\s*Ci\b", r"\1 microcurie", text)
    text = re.sub(r"(\d)\s*micro\s*Gy\b", r"\1 microgray", text)
    # Bache aakriti/teer chinh, sampark ke sankshipt shabd aur
    # vikiran ki aur ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⬰", " gola ").replace("⬱", " gola ")
    text = text.replace("⬲", " varg ").replace("⬳", " varg ")
    text = text.replace("⬴", " heera ").replace("⬵", " heera ")
    text = text.replace("⬶", " taara ").replace("⬷", " taara ")
    text = text.replace("⬸", " taara ").replace("⬹", " taara ")
    text = text.replace("⬺", " gola ").replace("⬻", " gola ")
    text = text.replace("⬼", " teer ").replace("⬽", " teer ")
    text = text.replace("⬾", " teer ").replace("⬿", " teer ")
    text = re.sub(r"\bOpp\.", "Opposite", text)
    text = re.sub(r"\bNr\.", "Near", text)
    text = re.sub(r"\bPh\.", "Phone", text)
    text = re.sub(r"\bMob\.", "Mobile", text)
    text = re.sub(r"\bTel\.", "Telephone", text)
    for abbr, word in (("fCi", "femtocurie"), ("nCi", "nanocurie"),
                       ("µrem", "microrem"), ("nrem", "nanorem")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # µ pehle "micro" ban chuka hota hai, isliye µrem alag pakdo.
    text = re.sub(r"(\d)\s*micro\s*rem\b", r"\1 microrem", text)
    # Bache teer chinh, pate ke sankshipt shabd aur vikiran ki aur
    # ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⭀", " teer ").replace("⭁", " teer ")
    text = text.replace("⭂", " teer ").replace("⭃", " teer ")
    text = text.replace("⭄", " teer ").replace("⭅", " teer ")
    text = text.replace("⭆", " teer ").replace("⭇", " teer ")
    text = text.replace("⭈", " teer ").replace("⭉", " teer ")
    text = text.replace("⭊", " teer ").replace("⭋", " teer ")
    text = text.replace("⭌", " teer ").replace("⭍", " teer ")
    text = text.replace("⭎", " teer ").replace("⭏", " teer ")
    text = re.sub(r"\bLn\.", "Lane", text)
    text = re.sub(r"\bMkt\.", "Market", text)
    text = re.sub(r"\bPkt\.", "Pocket", text)
    for abbr, word in (("pSv", "picosievert"), ("fSv", "femtosievert"),
                       ("nBq", "nanobecquerel"), ("pBq", "picobecquerel")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # µ pehle "micro" ban chuka hota hai, isliye µBq alag pakdo.
    text = re.sub(r"(\d)\s*micro\s*Bq\b", r"\1 microbecquerel", text)
    # Bache taara/gola/teer chinh, pate ke sankshipt shabd aur
    # vikiran ki aur ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⭐", " taara ").replace("⭑", " taara ")
    text = text.replace("⭒", " taara ").replace("⭓", " panchkon ")
    text = text.replace("⭔", " panchkon ").replace("⭕", " gola ")
    text = text.replace("⭖", " andakar ").replace("⭗", " gola ")
    text = text.replace("⭘", " gola ").replace("⭙", " gola ")
    text = text.replace("⭚", " teer ").replace("⭛", " teer ")
    text = text.replace("⭜", " teer ").replace("⭝", " teer ")
    text = text.replace("⭞", " teer ").replace("⭟", " teer ")
    text = text.replace("⭠", " baayein teer ").replace("⭡", " upar teer ")
    text = text.replace("⭢", " daayein teer ").replace("⭣", " neeche teer ")
    text = text.replace("⭤", " baayein daayein teer ")
    text = text.replace("⭥", " upar neeche teer ")
    text = text.replace("⭦", " upar baayein teer ")
    text = text.replace("⭧", " upar daayein teer ")
    text = text.replace("⭨", " neeche daayein teer ")
    text = text.replace("⭩", " neeche baayein teer ")
    text = text.replace("⭪", " baayein teer ").replace("⭫", " upar teer ")
    text = text.replace("⭬", " daayein teer ").replace("⭭", " neeche teer ")
    text = text.replace("⭮", " ghadi ki disha mein teer ")
    text = text.replace("⭯", " ghadi ki ulti disha mein teer ")
    text = text.replace("⭰", " baayein teer ").replace("⭱", " upar teer ")
    text = text.replace("⭲", " daayein teer ").replace("⭳", " neeche teer ")
    text = text.replace("⭶", " upar baayein teer ")
    text = text.replace("⭷", " upar daayein teer ")
    text = text.replace("⭸", " neeche daayein teer ")
    text = text.replace("⭹", " neeche baayein teer ")
    text = text.replace("⭺", " baayein teer ").replace("⭻", " upar teer ")
    text = text.replace("⭼", " daayein teer ").replace("⭽", " neeche teer ")
    text = text.replace("⭾", " tab ").replace("⭿", " tab ")
    text = re.sub(r"\bApt\.", "Apartment", text)
    text = re.sub(r"\bSte\.", "Suite", text)
    text = re.sub(r"\bRm\.", "Room", text)
    for abbr, word in (("fBq", "femtobecquerel"), ("aBq", "attobecquerel"),
                       ("aSv", "attosievert"), ("aCi", "attocurie")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache triangle-head teer chinh, pate ke sankshipt shabd aur
    # vikiran ki aur ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⮀", " baayein daayein teer ")
    text = text.replace("⮁", " upar neeche teer ")
    text = text.replace("⮂", " daayein baayein teer ")
    text = text.replace("⮃", " neeche upar teer ")
    text = text.replace("⮄", " baayein teer ").replace("⮅", " upar teer ")
    text = text.replace("⮆", " daayein teer ").replace("⮇", " neeche teer ")
    text = text.replace("⮈", " baayein teer ").replace("⮉", " upar teer ")
    text = text.replace("⮊", " daayein teer ").replace("⮋", " neeche teer ")
    text = text.replace("⮌", " ghadi ki ulti disha mein teer ")
    text = text.replace("⮍", " ghadi ki ulti disha mein teer ")
    text = text.replace("⮎", " ghadi ki ulti disha mein teer ")
    text = text.replace("⮏", " ghadi ki ulti disha mein teer ")
    text = re.sub(r"\bCtr\.", "Center", text)
    text = re.sub(r"\bPlz\.", "Plaza", text)
    text = re.sub(r"\bFwy\.", "Freeway", text)
    for abbr, word in (("EBq", "exabecquerel"), ("PBq", "petabecquerel"),
                       ("aGy", "attogray"), ("fGy", "femtogray")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache return/triangle teer chinh, sadak ke sankshipt shabd aur
    # vikiran ki aur ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⮐", " return teer ").replace("⮑", " return teer ")
    text = text.replace("⮒", " upar teer ").replace("⮓", " neeche teer ")
    text = text.replace("⮔", " baayein teer ").replace("⮕", " daayein teer ")
    text = text.replace("⮖", " upar baayein teer ")
    text = text.replace("⮗", " upar daayein teer ")
    text = text.replace("⮘", " neeche daayein teer ")
    text = text.replace("⮙", " neeche baayein teer ")
    text = text.replace("⮚", " baayein teer ").replace("⮛", " daayein teer ")
    text = text.replace("⮜", " baayein teer ").replace("⮝", " daayein teer ")
    text = text.replace("⮞", " baayein teer ").replace("⮟", " daayein teer ")
    text = re.sub(r"\bExpy\.", "Expressway", text)
    text = re.sub(r"\bJct\.", "Junction", text)
    text = re.sub(r"\bPkwy\.", "Parkway", text)
    for abbr, word in (("ZBq", "zettabecquerel"), ("YBq", "yottabecquerel"),
                       ("zGy", "zeptogray"), ("yGy", "yoctogray")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache lambe-nok aur ghumaavdaar teer chinh, jagah ke sankshipt
    # shabd aur vikiran ki aur ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⮠", " neeche baayein teer ")
    text = text.replace("⮡", " neeche daayein teer ")
    text = text.replace("⮢", " upar baayein teer ")
    text = text.replace("⮣", " upar daayein teer ")
    text = text.replace("⮤", " baayein upar teer ")
    text = text.replace("⮥", " daayein upar teer ")
    text = text.replace("⮦", " baayein neeche teer ")
    text = text.replace("⮧", " daayein neeche teer ")
    text = text.replace("⮨", " ghumaavdaar neeche baayein teer ")
    text = text.replace("⮩", " ghumaavdaar neeche daayein teer ")
    text = text.replace("⮪", " ghumaavdaar upar baayein teer ")
    text = text.replace("⮫", " ghumaavdaar upar daayein teer ")
    text = text.replace("⮬", " ghumaavdaar baayein upar teer ")
    text = text.replace("⮭", " ghumaavdaar daayein upar teer ")
    text = text.replace("⮮", " ghumaavdaar baayein neeche teer ")
    text = text.replace("⮯", " ghumaavdaar daayein neeche teer ")
    text = re.sub(r"\bTwp\.", "Township", text)
    text = re.sub(r"\bTrl\.", "Trail", text)
    text = re.sub(r"\bHbr\.", "Harbor", text)
    for abbr, word in (("zSv", "zeptosievert"), ("ySv", "yoctosievert"),
                       ("zCi", "zeptocurie"), ("yCi", "yoctocurie")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache ribbon teer aur ballot/circle chinh, sadak ke sankshipt
    # shabd aur vikiran ki aur ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⮰", " ribbon neeche baayein teer ")
    text = text.replace("⮱", " ribbon neeche daayein teer ")
    text = text.replace("⮲", " ribbon upar baayein teer ")
    text = text.replace("⮳", " ribbon upar daayein teer ")
    text = text.replace("⮴", " ribbon baayein upar teer ")
    text = text.replace("⮵", " ribbon daayein upar teer ")
    text = text.replace("⮶", " ribbon baayein neeche teer ")
    text = text.replace("⮷", " ribbon daayein neeche teer ")
    text = text.replace("⮸", " upar teer ").replace("⮹", " upar teer ")
    text = text.replace("⮺", " safed varg ").replace("⮻", " safed kaala varg ")
    text = text.replace("⮼", " kaala varg ").replace("⮽", " ballot box ")
    text = text.replace("⮾", " gola cross ").replace("⮿", " gola cross ")
    text = re.sub(r"\bAly\.", "Alley", text)
    text = re.sub(r"\bXing\.", "Crossing", text)
    text = re.sub(r"\bCres\.", "Crescent", text)
    for abbr, word in (("ESv", "exasievert"), ("PSv", "petasievert"),
                       ("EGy", "exagray"), ("PGy", "petagray")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache kaale aakriti chinh, sadak ke sankshipt shabd aur vikiran
    # ki aur ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⯀", " kaala varg ").replace("⯁", " kaala heera ")
    text = text.replace("⯂", " kaala panchbhuj ").replace("⯃", " kaala ashtabhuj ")
    text = text.replace("⯄", " kaala ashtabhuj ")
    text = text.replace("⯅", " kaala upar tribhuj ")
    text = text.replace("⯆", " kaala neeche tribhuj ")
    text = text.replace("⯇", " kaala baayein tribhuj ")
    text = text.replace("⯈", " kaala daayein tribhuj ")
    text = text.replace("⯉", " Neptune chinh ")
    text = text.replace("⯊", " upar aadha kaala gola ")
    text = text.replace("⯋", " neeche aadha kaala gola ")
    text = text.replace("⯌", " kaala chaar nok chinh ")
    text = text.replace("⯍", " ghuma kaala chaar nok chinh ")
    text = text.replace("⯎", " safed chaar nok chinh ")
    text = text.replace("⯏", " ghuma safed chaar nok chinh ")
    text = re.sub(r"\bTerr\.", "Terrace", text)
    text = re.sub(r"\bGdn\.", "Garden", text)
    text = re.sub(r"\bMnr\.", "Manor", text)
    for abbr, word in (("RSv", "ronnasievert"), ("QSv", "quettasievert"),
                       ("RGy", "ronnagray"), ("QGy", "quettagray")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache sthiti/grah chinh, sadak ke sankshipt shabd aur vikiran
    # ki aur ikaiyaan bhi poore shabdon mein bolo.
    text = text.replace("⯐", " varg sthiti chinh ")
    text = text.replace("⯑", " anishchitta chinh ")
    text = text.replace("⯒", " samooh chinh ")
    text = text.replace("⯓", " Pluto chinh ").replace("⯔", " Pluto chinh ")
    text = text.replace("⯕", " Pluto chinh ").replace("⯖", " Pluto chinh ")
    text = text.replace("⯗", " Transpluto chinh ")
    text = text.replace("⯘", " Proserpina chinh ")
    text = text.replace("⯙", " Astraea chinh ")
    text = text.replace("⯚", " Hygiea chinh ")
    text = text.replace("⯛", " Pholus chinh ")
    text = text.replace("⯜", " Nessus chinh ")
    text = text.replace("⯝", " safed chaand chinh ")
    text = text.replace("⯞", " cross par kaala heera ")
    text = text.replace("⯟", " chaand chinh ")
    text = re.sub(r"\bCir\.", "Circle", text)
    text = re.sub(r"\bCswy\.", "Causeway", text)
    text = re.sub(r"\bSqr\.", "Square", text)
    for abbr, word in (("RBq", "ronnabecquerel"), ("QBq", "quettabecquerel"),
                       ("rBq", "rontobecquerel"), ("qBq", "quectobecquerel")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache nakshatra/grah chinh, sadak ke sankshipt shabd aur vikiran
    # ki aur ikaiyaan bhi poore shabdon mein bolo.
    for ch in "⯠⯡⯢⯣⯤⯥⯦⯧⯨⯩⯪⯫⯬⯭⯮⯯":
        text = text.replace(ch, " nakshatra chinh ")
    text = re.sub(r"\bAlly\.", "Alley", text)
    text = re.sub(r"\bTrce\.", "Terrace", text)
    for abbr, word in (("RCi", "ronnacurie"), ("QCi", "quettacurie"),
                       ("rCi", "rontocurie"), ("qCi", "quectocurie")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache Eris/Sedna/jyotish chinh, sadak ke sankshipt shabd aur
    # vikiran ki aur ikaiyaan bhi poore shabdon mein bolo.
    for ch in "⯰⯱⯲⯳⯴⯵⯶⯷⯸⯹⯺⯻⯼⯽⯾⯿":
        text = text.replace(ch, " jyotish chinh ")
    text = re.sub(r"\bRdg\.", "Ridge", text)
    text = re.sub(r"\bHts\.", "Heights", text)
    for abbr, word in (("TSv", "terasievert"), ("GSv", "gigasievert"),
                       ("TGy", "teragray"), ("GGy", "gigagray")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # Bache Glagolitic akshar, sadak ke sankshipt shabd aur vikiran
    # ki aam ikaiyaan (kSv/MSv/MGy/kCi/Ci aadi) bhi shabdon mein bolo.
    for ch in "ⰀⰁⰂⰃⰄⰅⰆⰇⰈⰉⰊⰋⰌⰍⰎⰏ":
        text = text.replace(ch, " Glagolitic akshar ")
    text = re.sub(r"\bBch\.", "Beach", text)
    text = re.sub(r"\bCyn\.", "Canyon", text)
    for abbr, word in (("kSv", "kilosievert"), ("MSv", "megasievert"),
                       ("rSv", "rontosievert"), ("qSv", "quectosievert"),
                       ("MGy", "megagray"), ("kCi", "kilocurie"),
                       ("MCi", "megacurie"), ("Ci", "curie")):
        text = re.sub(r"(\d)\s*" + abbr + r"\b", r"\1 " + word, text)
    # College notes ki aam compound ikaiyaan bhi poore shabdon mein
    # bolo. Slash upar "by" ban chuka hota hai, isliye kg/m3 jaise
    # roop yahan unke badle hue shabdon se pakde jaate hain.
    for pattern, word in (
        (r"(\d)\s*kmph\b", r"\1 kilometres per hour"),
        (r"(\d)\s*mps\b", r"\1 metres per second"),
        (r"(\d)\s*sq\.?\s*ft\.?\b", r"\1 square feet"),
        (r"(\d)\s*sq\.?\s*m\.?\b", r"\1 square metres"),
        (r"(\d)\s*sq\.?\s*km\.?\b", r"\1 square kilometres"),
        (r"(\d)\s*cu\.?\s*ft\.?\b", r"\1 cubic feet"),
        (r"(\d)\s*cu\.?\s*m\.?\b", r"\1 cubic metres"),
        (r"(\d)\s*deg\.?\s*C\b", r"\1 degree Celsius"),
        (r"(\d)\s*deg\.?\s*F\b", r"\1 degree Fahrenheit"),
        (r"(\d)\s*deg\.?\b", r"\1 degrees"),
    ):
        text = re.sub(pattern, word, text, flags=re.I)
    for old, new in (
        ("kilogram by m3", "kilograms per cubic metre"),
        ("gram by cm3", "grams per cubic centimetre"),
        ("gram by L", "grams per litre"),
        ("mole by L", "moles per litre"),
        ("watt by m2", "watts per square metre"),
        ("watt by kg", "watts per kilogram"),
        ("newton by m2", "newtons per square metre"),
        ("newton by kg", "newtons per kilogram"),
        ("joule by kg", "joules per kilogram"),
        ("joule by mole", "joules per mole"),
        ("litre by min", "litres per minute"),
        ("millilitre by min", "millilitres per minute"),
        ("feet by sec", "feet per second"),
        ("feet by second", "feet per second"),
        ("feet by s", "feet per second"),
        ("feet by min", "feet per minute"),
        ("kilometre by sec", "kilometres per second"),
        ("kilometre by second", "kilometres per second"),
        # Power wala roop (g/cm^3, N/m^2) upar wale bina-power
        # roop (g/cm3, N/m2) se alag banta hai — "^" pehle
        # "power" ban chuka hota hai, isliye ye yahan alag se.
        ("gram by cm power 3", "grams per cubic centimetre"),
        ("kilogram by m power 3", "kilograms per cubic metre"),
        ("newton by m power 2", "newtons per square metre"),
        ("watt by m power 2", "watts per square metre"),
        ("kilogram by cm power 2", "kilograms per square centimetre"),
        # Daam/raftaar wali compound ikaiyaan bhi "by" nahi,
        # "per" bolo; hr/sec wala roop bhi yahi pakda jata hai.
        ("rupees by kg", "rupees per kilogram"),
        ("rupees by kilogram", "rupees per kilogram"),
        ("rupees by L", "rupees per litre"),
        ("rupees by litre", "rupees per litre"),
        ("rupees by km", "rupees per kilometre"),
        ("rupees by kilometre", "rupees per kilometre"),
        ("litre by hr", "litres per hour"),
        ("litre by hour", "litres per hour"),
        ("metre by hr", "metres per hour"),
        ("metre by hour", "metres per hour"),
        ("mole by litre", "moles per litre"),
        # feet by sec/second upar pehle rakhe hain, warna
        # "feet by s" unpar chipak kar "secondec" bana deta tha.
        ("rev by min", "revolutions per minute"),
        ("metres per second2", "metres per second square"),
        ("metres per second power 2", "metres per second square"),
    ):
        text = text.replace(old, new)
    # Bacha "power 2/3" (x^2, x^{2}, sin^2 x, x ** 2) square/cube
    # bolo — ganit mein professor yahi bolta hai. Ikai wale roop
    # (N/m^2, g/cm^3) upar pehle badal chuke hain, isliye ye safai
    # unke baad hai. "power 23/2.5" aur "2 ki power 3" na phanse.
    # Brace wala negative exponent (e^{-x}) "power -x" bacha tha,
    # uska minus bhi shabd mein bolo.
    text = re.sub(r"(?<!ki )\bpower 2([a-zA-Z])", r"square \1", text)
    text = re.sub(r"(?<!ki )\bpower 3([a-zA-Z])", r"cube \1", text)
    text = re.sub(r"(?<!ki )\bpower 2(?![\d.])", "square", text)
    text = re.sub(r"(?<!ki )\bpower 3(?![\d.])", "cube", text)
    text = re.sub(r"\bpower -", "power minus ", text)
    # 07/12/2026 ko professor "07 by 12 by 2026" na bole; chaar ank
    # wala saal ho to ye date hai, fraction nahi.
    text = re.sub(r"\b(\d{1,2}) by (\d{1,2}) by (\d{4})\b",
                  r"\1 slash \2 slash \3", text)
    # Bache Glagolitic akshar aur college ke aam sankshipt shabd bhi
    # poore shabdon mein bolo, warna professor inhe akshar-akshar ya
    # galat shabd ki tarah padh deta hai.
    for ch in "ⰐⰑⰒⰓⰔⰕⰖⰗⰘⰙⰚⰛⰜⰝⰞⰟ":
        text = text.replace(ch, " Glagolitic akshar ")
    text = re.sub(r"\bHOD\b", "Head of Department", text)
    text = re.sub(r"\bHoD\b", "Head of Department", text)
    text = re.sub(r"\bUG\b", "undergraduate", text)
    text = re.sub(r"\bPG\b", "postgraduate", text)
    # MCQs/PYQs upar camelCase niyam se MC Qs/PY Qs ban chuke hote hain.
    text = re.sub(r"\bMC\s+Qs\b", "M C Qs", text)
    text = re.sub(r"\bMCQ\b", "M C Q", text)
    text = re.sub(r"\bPY\s+Qs\b", "previous year questions", text)
    text = re.sub(r"\bPYQ\b", "previous year question", text)
    text = re.sub(r"\bNOC\b", "N O C", text)
    text = re.sub(r"\bASAP\b", "A S A P", text, flags=re.I)
    text = re.sub(r"\bappt\.", "appointment", text, flags=re.I)
    text = re.sub(r"\bEstd\.", "Established", text)
    text = re.sub(r"\bRegd\.", "Registered", text)
    # Bina dot / chhote akshar wale aam sankshipt bhi poore bolo:
    # etc/misc/esp/incl/excl vaise ke vaise rehte the, dr. Sharma /
    # prof verma mein Doctor/Professor nahi banta tha, rs. 500 aur
    # jan/dec mein (Hindi sandarbh) atke the, 1 l / 5 ltr litre
    # nahi bante the. Sandarbh rakha hai taaki /etc/passwd wala
    # "by etc by", dr hai, mar gaya, pH 7, sol music na phanse.
    text = re.sub(r"(?<!by )(?<!slash )\betc\b(?!\s+(?:by|slash)\b)",
                  "vagera", text,
                  flags=re.I)
    text = re.sub(r"\bmisc\b(?=\s+(?!hai\b|tha\b|hoga\b)\w)",
                  "miscellaneous", text, flags=re.I)
    text = re.sub(r"\besp\b(?=\s+(?!hai\b|tha\b)\w)",
                  "khaas taur par", text, flags=re.I)
    text = re.sub(r"\bincl\b(?=\s+(?!hai\b|tha\b)\w)",
                  "including", text, flags=re.I)
    text = re.sub(r"\bexcl\b(?=\s+(?!hai\b|tha\b)\w)",
                  "excluding", text, flags=re.I)
    text = re.sub(r"\bdr\.?\s+(?!(?:hai|aaye|aaya|ne|ko|ka|ki|se|"
                  r"mein|par|bhi|aur)\b)(?=[A-Za-z])",
                  "Doctor ", text, flags=re.I)
    text = re.sub(r"\bprof\.?\s+(?!(?:hai|aaye|aaya|ne|ko|ka|ki|se|"
                  r"mein|par|bhi|aur)\b)(?=[A-Za-z])",
                  "Professor ", text, flags=re.I)
    text = re.sub(r"\brs\.\s*(\d+(?:,\d+)*(?:\.\d+)?)",
                  r"\1 rupees", text, flags=re.I)
    for _abbr, _full in (("jan", "January"), ("feb", "February"),
                         ("mar", "March"), ("apr", "April"),
                         ("jun", "June"), ("jul", "July"),
                         ("aug", "August"), ("sept", "September"),
                         ("sep", "September"), ("oct", "October"),
                         ("nov", "November"), ("dec", "December")):
        text = re.sub(r"\b" + _abbr + r"\b(?=\s+(?:mein|tak|baad|"
                      r"pehle|mahine|mahina)\b)", _full, text)
        text = re.sub(r"(\d\s+)" + _abbr + r"\b(?=\s+(?:se|ko|mein|"
                      r"tak)\b)", r"\g<1>" + _full, text)
    text = re.sub(r"(\d)\s*ltr\.?\b", r"\1 litre", text, flags=re.I)
    text = re.sub(r"(\d)\s+l\b", r"\1 litre", text)
    text = re.sub(r"\bopp\b(?=\s+(?!hai\b|tha\b)\w)", "opposite",
                  text, flags=re.I)
    text = re.sub(r"\bnr\b(?=\s+(?!hai\b|tha\b)\w)", "near", text,
                  flags=re.I)
    text = re.sub(r"\bph\.\s*(?=\d)", "phone ", text, flags=re.I)
    text = re.sub(r"\bph\.?\s+(?=number\b|no\b)", "phone ", text,
                  flags=re.I)
    text = re.sub(r"\bet al\b", "aur saathi", text, flags=re.I)
    text = re.sub(r"\bques(?=\s*\d)", "question", text, flags=re.I)
    text = re.sub(r"\bans(?=\s*\d)", "answer", text, flags=re.I)
    text = re.sub(r"\bsol(?=\s*\d)", "solution", text, flags=re.I)
    text = re.sub(r"\bex(?=\s*\d)", "example", text, flags=re.I)
    text = re.sub(r"\bfig\s*:\s*(?=\d)", "figure ", text, flags=re.I)
    text = re.sub(r"\bapprox\b(?=\s+(?:value|number|amount|marks|"
                  r"students|time|cost|price|weight|height|length|"
                  r"distance)\b)", "lagbhag", text, flags=re.I)
    text = re.sub(r"\bdept\b(?=\s+(?!hai\b|tha\b)\w)", "Department",
                  text, flags=re.I)
    text = re.sub(r"\bgovt\b(?=\s+(?!hai\b|tha\b)\w)", "Government",
                  text, flags=re.I)
    text = re.sub(r"\buniv\b(?=\s+(?!hai\b|tha\b)\w)", "University",
                  text, flags=re.I)
    text = re.sub(r"\bFY(?=\s*\d{4}\b)", "financial year", text)
    text = re.sub(r"\bB dot Ed\b", "B Ed", text, flags=re.I)
    text = re.sub(r"\bM dot Ed\b", "M Ed", text, flags=re.I)
    text = re.sub(r"\bH dot number\s*(\d)", r"House Number \1", text)
    text = re.sub(r"\bw dot e dot f\b", "with effect from", text)
    # Vigyaan/ganit ke compound roop bhi saaf bolo: litre/sec,
    # L/s, ml/s, rad/s, mol/l, g/l, km/l, m/min aur m/s2 mein
    # "by" reh jata tha (ank ke bina wale km/hr, g/cm3, N/m2 bhi),
    # kmpl/wpm/MP/ft2/in2/sq cm vaise ke vaise the, aur ganit
    # sandarbh mein x2/sin2 x/mc2/(a+b)2 mein square nahi bolta
    # tha. Algebra wala square sirf plus/minus/barabar/guna ya
    # pi ke sandarbh mein hai, taaki x2 variable, a2 size paper
    # aur B2 vitamin na phansein.
    for _old, _new in (
            ("litre by sec", "litres per second"),
            ("litre by second", "litres per second"),
            ("litre by s", "litres per second"),
            ("millilitre by sec", "millilitres per second"),
            ("millilitre by s", "millilitres per second"),
            ("radian by sec", "radians per second"),
            ("radian by s", "radians per second"),
            ("mole by l", "moles per litre"),
            ("gram by l", "grams per litre"),
            ("kilometre by l", "kilometres per litre"),
            ("metre by minute", "metres per minute"),
            ("metre by min", "metres per minute"),
            ("metre by s2", "metres per second square"),
            ("m by s2", "metres per second square"),
            ("kilometre by h2", "kilometres per hour square"),
            ("km by hr", "kilometres per hour"),
            ("km by h", "kilometres per hour"),
            ("g by cm3", "grams per cubic centimetre"),
            ("kg by m3", "kilograms per cubic metre"),
            ("N by m2", "newtons per square metre"),
            ("W by m2", "watts per square metre"),
            ("J by kg", "joules per kilogram")):
        text = re.sub(r"\b" + re.escape(_old) + r"\b", _new, text)
    for _pat, _word in (
            (r"(\d)\s*kmpl\b", r"\1 kilometres per litre"),
            (r"(\d)\s*wpm\b", r"\1 words per minute"),
            (r"(\d)\s*MP\b", r"\1 megapixel"),
            (r"(\d)\s*ft2\b", r"\1 square feet"),
            (r"(\d)\s*in2\b", r"\1 square inches"),
            (r"(\d)\s*yd2\b", r"\1 square yards"),
            (r"(\d)\s*sq\.?\s*cm\.?\b", r"\1 square centimetres"),
            (r"(\d)\s*cu\.?\s*cm\.?\b", r"\1 cubic centimetres")):
        text = re.sub(_pat, _word, text)
    text = re.sub(r"\b(sin|cos|tan|cot|sec|cosec)2\b",
                  r"\1 square", text)
    # Hyperbolic/inverse trig aur sec/csc/cot ke chhote naam
    # vaise ke vaise bachte the: sinh(x) "sinh of x", arcsin(x)
    # "arcsin of x", sec(x) "sec of x", exp(x) "exp of x" —
    # awaaz inhe ajnabee shabd ki tarah padh sakti thi. Poora
    # naam bolo; sirf "of" wala ya ek-akshar/Greek arg wala roop
    # pakdo taaki 5 sec (second), cot bed, exp growth, asin(x)
    # code aur second/section/cotton na phansein. sin^2(x) /
    # tan^2(theta) / ln^2(x) mein bracket bachta tha ("sin
    # square(x)"), saada arg par bracket hata kar bolo;
    # sin^2(x+1) wala operator arg pehle se "of" banta hai.
    text = re.sub(
        r"\b(sin|cos|tan|sec|csc|cot|sinh|cosh|tanh|coth|sech|"
        r"csch|ln|log|exp)\s+(square|cube)\s*"
        r"\(([A-Za-z0-9θφωλμπ]{1,12})\)",
        r"\1 \2 \3", text, flags=re.I)
    _trig_full = {
        "sinh": "hyperbolic sine", "cosh": "hyperbolic cosine",
        "tanh": "hyperbolic tangent",
        "coth": "hyperbolic cotangent",
        "sech": "hyperbolic secant",
        "csch": "hyperbolic cosecant",
        "arcsinh": "arc hyperbolic sine",
        "arccosh": "arc hyperbolic cosine",
        "arctanh": "arc hyperbolic tangent",
        "arcsin": "arc sine", "arccos": "arc cosine",
        "arctan": "arc tangent", "arcsec": "arc secant",
        "arccsc": "arc cosecant", "arccot": "arc cotangent",
        "sec": "secant", "csc": "cosecant", "cot": "cotangent",
        "exp": "exponential"}
    text = re.sub(
        r"\b(arcsinh|arccosh|arctanh|arcsin|arccos|arctan|"
        r"arcsec|arccsc|arccot|sinh|cosh|tanh|coth|sech|csch|"
        r"sec|csc|cot|exp)(?=\s+(?:of|square|cube)\b|"
        r"\s+(?:[A-Za-zθφωλμπ]|theta|alpha|beta|gamma|phi|pi|"
        r"\d+(?:\.\d+)?[xyz]?)(?![A-Za-z0-9]))",
        lambda m: _trig_full[m.group(1).lower()], text,
        flags=re.I)
    text = re.sub(r"\bmc2\b", "m c square", text)
    text = re.sub(r"\)\s*2\b", ") square", text)
    text = re.sub(r"\)\s*3\b", ") cube", text)
    # Subscript joda square-niyam se pehle: y2 - y1 "y square
    # minus y 1", a1 + a2 "a 1 plus a square", x1 + x2 roots,
    # v2 + v1 average bolta tha — ek hi akshar ke 0/1 se shuru
    # hone wale jode (1-2, 2-1, 0-1, 1-3) subscript hain.
    # a2 + b2 / x2 + y2 (alag akshar), x2 + 2x + 1, a2 = 25
    # aur a2 + a3 plain square/cube hi rehte hain.
    def _subscript_pair(m):
        first, second = int(m.group(2)), int(m.group(4))
        if first == second or min(first, second) > 1 \
                or max(first, second) > 3:
            return m.group(0)
        return "%s %s %s %s %s" % (
            m.group(1), m.group(2), m.group(3),
            m.group(1), m.group(4))
    text = re.sub(r"\b([a-z])(\d)\s+(plus|minus)\s+\1(\d)\b",
                  _subscript_pair, text)
    # Subscript joda sirf plus/minus ke aas-paas nahi hota:
    # v1 = 10, v2 = 20 mein v2 "v square", n1 sin theta1 =
    # n2 sin theta2 mein n2 "n square" aur theta1/theta2
    # chipke bolta tha. Ek hi vaakya mein usi akshar ka
    # 0/1/3 wala roop ho to 2 wala bhi subscript hai; a2 + b2
    # / x2 + 2x (joda nahi) square hi rehte hain. Greek naam
    # ke baad wala ank bhi subscript hai (theta 1/theta 2).
    def _subscript_general(segment):
        letters = set(re.findall(r"\b([a-z])[013]\b", segment))
        for letter in letters:
            segment = re.sub(r"\b" + letter + r"2\b",
                             letter + " 2", segment)
        return segment

    text = "".join(
        part if part in ".;\n" else _subscript_general(part)
        for part in re.split(r"([.;\n])", text))
    text = re.sub(
        r"\b(theta|alpha|beta|gamma|delta|epsilon|lambda|mu|"
        r"sigma|phi|omega|rho)(\d)\b", r"\1 \2", text)
    text = re.sub(r"(?<![A-Za-z0-9])([a-z])2"
                  r"(?=\s+(?:plus|minus|barabar|guna)\b)",
                  r"\1 square", text)
    text = re.sub(r"\b(plus|minus|barabar|guna)\s+([a-z])2\b",
                  r"\1 \2 square", text)
    text = re.sub(r"\bpi\s+([a-z])2\b", r"pi \1 square", text)
    # Video resolution 1080p/720p aur rasayan pH saaf bolo:
    # "1080p" vaise ka vaise reh jata tha aur "pH" ek shabd ban jata tha.
    # Sirf jaane-pehchane resolution ank, taaki 500 pm / 10 p na phanse.
    text = re.sub(r"\b(144|240|360|480|540|720|1080|1440|2160|4320)p(\d{2,3})\b",
                  r"\1 p \2 frames per second", text)
    text = re.sub(r"\b(144|240|360|480|540|720|1080|1440|2160|4320)p\b",
                  r"\1 p", text)
    text = re.sub(r"\bpH\b", "p H", text)
    # Rasayan ke p-scale aur equilibrium constant bhi akshar-akshar
    # bolo: pOH ek shabd, pKa "p Ka", Ka/Kb/Kw vaise ke vaise rehte
    # the. Ka/Kb akele tabhi jab aage value/constant/barabar/ank ho,
    # taaki Hindi "Ka hai ye sawal" na phanse.
    text = re.sub(r"\bpOH\b", "p O H", text)
    text = re.sub(r"\bpK(sp|a|b|w|c|p)\b", r"p K \1", text)
    # Upar ke kisi niyam se pKa pehle hi "p Ka" ban chuka ho to bhi.
    text = re.sub(r"\bp K(sp|a|b|w|c|p)\b", r"p K \1", text)
    text = re.sub(r"\bK(sp|a|b|w|c|p)(?=\s+(?:value|constant|"
                  r"barabar)\b|\s*=\s*\d|\s+\d)",
                  r"K \1", text)
    # Ank chipka pH (pH7) aur subscript variable (x1, x10, v0,
    # a2, A4 paper) vaise ke vaise bachte the; awaaz inhe ek
    # shabd jaisa padh sakti thi. Upar ke niyam Q1, m2, sin2,
    # mc2, H2O pehle hi sambhal chuke hain, ve nahi phanste.
    text = re.sub(r"\bpH(?=\d)", "p H ", text)
    text = re.sub(r"\b([A-Za-z])(\d{1,3})\b", r"\1 \2", text)
    # Smart quotes/dash/ellipsis aam chinhon mein taaki rukna sahi aaye.
    # Ank-range wala en/em dash pehle "se" bane (Chapter 5–7 -> 5 se 7),
    # warna comma ban kar range ka matlab kho jata tha.
    text = re.sub(r"(\d)\s*[–—]\s*(\d)", r"\1 se \2", text)
    text = text.replace("—", ", ").replace("–", ", ").replace("…", ".")
    text = text.replace("“", '"').replace("”", '"')
    text = text.replace("‘", "'").replace("’", "'").replace("\\", " ")
    text = re.sub(r"[*#`_~{}\[\]]+", " ", text)
    text = text.replace("&", " and ").replace("%", " percent ")
    # ₹100 ko "100 rupees" bolo, "rupees 100" nahi.
    text = re.sub(r"₹\s*(\d+(?:,\d+)*(?:\.\d+)?)", r"\1 rupees", text)
    text = text.replace("₹", " rupees ")
    # $100 / €100 / £100 bhi rakam pehle, currency baad mein bolo.
    for sign, word in (("$", "dollars"), ("€", "euros"), ("£", "pounds"),
                       ("¥", "yen")):
        text = re.sub(re.escape(sign) + r"\s*(\d+(?:,\d+)*(?:\.\d+)?)",
                      r"\1 " + word, text)
        text = text.replace(sign, " " + word + " ")
    # Shabd + chinh dohraav aakhir mein saaf karo: Summation Σ
    # "Summation sigma", Product Π "Product pi", Limit lim
    # "Limit limit,", Star * "Star guna", at @ "at at" banta
    # tha. iff/implies ke saath wala <=> / => bhi dohra tha:
    # "iff a <=> b" ko "a iff b" aur "implies a => b" ko
    # "a implies b" bolo; akela <=> spaceship aur akela =>
    # isliye vaise hi rahen.
    text = re.sub(r"\b(summation|sum)\s+(?:sigma|summation)\b",
                  r"\1", text, flags=re.I)
    # "sigma Σ_{i=1}^n" / "pi Π_{i=1}^n" mein chinh ab
    # summation/product banta hai, pehle wala naam dohra
    # hai — sirf operator wala shabd rakho.
    text = re.sub(r"\bsigma\s+summation\b", "summation", text,
                  flags=re.I)
    text = re.sub(r"\bpi\s+product\b", "product", text,
                  flags=re.I)
    text = re.sub(r"\b(product)\s+pi\b", r"\1", text, flags=re.I)
    text = re.sub(r"\b(limit)\s+limit\b", r"\1", text, flags=re.I)
    # Baaki operator naam + chinh/shabd roop bhi dohre bolte
    # the: The integral int_a^b "integral integral", product
    # prod_{k=1}^n, union bigcup_{i=1}^n, intersection
    # bigcap, coproduct coprod, direct sum bigoplus, tensor
    # product bigotimes, or bigvee "or or", and bigwedge,
    # The maximum max_{x} / minimum min_{x} / supremum
    # sup_{x} / infimum inf_{x}. Sirf chipka dohra naam ek
    # karo; integral value / product of / maximum value /
    # the maximum is max_{x} nahi phanste. Bina-limit
    # "integral int f(x) dx" mein int chipka bachta tha,
    # woh bhi ek karo.
    text = re.sub(
        r"\b(integral|product|union|intersection|coproduct"
        r"|maximum|minimum|supremum|infimum)\s+\1\b",
        r"\1", text, flags=re.I)
    text = re.sub(r"\b(direct sum|tensor product)\s+\1\b",
                  r"\1", text, flags=re.I)
    text = re.sub(r"\b(or|and)\s+\1\b", r"\1", text, flags=re.I)
    text = re.sub(r"\b(integral)\s+int\s+(?=\w+ of\b)",
                  r"\1 ", text, flags=re.I)
    text = re.sub(r"\b(star)\s+guna\b", r"\1", text, flags=re.I)
    text = re.sub(r"\b(at)\s+at\b", r"\1", text, flags=re.I)
    text = re.sub(r"\biff\s+(\w+)\s+spaceship comparison\s+",
                  r"\1 iff ", text, flags=re.I)
    # Tark/ganit mein P <=> Q ka matlab "if and only if" hai,
    # "spaceship comparison" code (Ruby/PHP) wala matlab hai.
    # Sirf ek-bade-akshar wale kathan (P, Q) par badlo;
    # a <=> b code wala roop vaise hi rahe.
    text = re.sub(r"\b([A-Z])\s+spaceship comparison\s+([A-Z])\b",
                  r"\1 if and only if \2", text)
    text = re.sub(r"\biff\s+(\w+)\s+if and only if\s+",
                  r"\1 iff ", text, flags=re.I)
    text = re.sub(r"\bimplies\s+(\w+)\s+isliye\s+",
                  r"\1 implies ", text, flags=re.I)
    # Rating wala taara guna ban jata tha: 5* rating / 5 * hotel
    # mein * star hai, guna nahi. Sirf rating/star/hotel ke
    # pehle wala ank-taara badlo; 2*3 guna hi rahe.
    text = re.sub(r"(\d(?:\.\d+)?)\s*guna\s+(rating|star|hotel)\b",
                  r"\1 star \2", text, flags=re.I)
    # ₹1 lakh / Rs 1 lakh "1 rupees lakh" banta tha; rakam ka
    # paimaana pehle, rupees baad mein bolo.
    text = re.sub(r"(\d+(?:\.\d+)?)\s+rupees\s+"
                  r"(lakh|crore|arab|thousand|million|billion)\b",
                  r"\1 \2 rupees", text, flags=re.I)
    # Ion charge ka spaced roop SO4 2- / CO3 2- mein minus
    # bachta tha (Ca2+ plus banta tha). Sirf hai/ion/charge
    # se pehle ya vaakya-ant wala ank-minus badlo.
    text = re.sub(r"\b(\d+)-(?=\s+(?:hai|ion|charge)\b|\s*$)",
                  r"\1 minus", text, flags=re.I)
    # Ganit grouping bracket vaise ke vaise bachte the:
    # 2(x+1), (a+b)(a-b), (n-1)d, (x+1) square mein bracket
    # awaaz mein ya to gayab hota tha ya rukawat banta tha, aur
    # chipka guna bhi nahi bolta tha. Sirf andar plus/minus/
    # guna/by wala chhota bracket "bracket ..." bolo, chipke
    # operand ke beech guna jodo; coordinate (2,3), Section
    # 5(a), (hello), print(x) nahi phanste. theta(n)/Omega(n)
    # ke bracket bhi bachte the, "of" bolo.
    text = re.sub(r"\b(theta|Theta|Omega|omega)\(([^()]{1,30})\)",
                  r"\1 of \2", text)
    # Nested function ke bahari bracket bachte the: f(g(x))
    # "f(g of x)", sin(cos(x)) "sin(cos of x)" aur triple
    # f(g(h(x))) mein do bracket bachte the. Andar wala pehle
    # "of" ban chuka hota hai, isliye "of" wale arg ka bracket
    # bhi "of" bolo; triple ke liye teen baar chalao.
    # print(x) code, A(2,3) coordinate, Section 5(a) nahi
    # phanste kyunki unke arg mein "of" nahi hota.
    for _ in range(3):
        text = re.sub(
            r"\b([A-Za-z]|sin|cos|tan|cot|sec|cosec|log|exp)"
            r"\(([^()]*\bof\b[^()]*)\)", r"\1 of \2", text,
            flags=re.I)
    # sqrt(sin(x)) / ln(cos(x)) mein band bracket aakhir mein
    # bachta tha ("square root of sin of x)"), kyunki sqrt/ln
    # ka saada-arg niyam nested bracket par nahi lagta aur
    # sirf khula bracket "of" banta hai. Dusra "of" ho tabhi
    # bacha band bracket hatao; "(square root of 16)" wala
    # asal band bracket nahi phansta.
    text = re.sub(
        r"\b(square root of|natural log of|cube root of) "
        r"([A-Za-z]+ of [^()]+)\)", r"\1 \2", text)
    # f(x+1) grouping niyam se "f guna bracket x plus 1" ban
    # jata tha aur g(2x)/f(2) bracket samet bachte the — ye
    # guna nahi, function hai. Sirf f/g/h naam aur bina-comma
    # wala chhota arg "of" bolo; x(x+1) wala guna, A(2,3)
    # coordinate aur h(x,y) (pehle ban chuka) nahi phanste.
    text = re.sub(r"(?<![\w.])([fghFGH])\(([^(),]{1,30})\)",
                  r"\1 of \2", text)
    # Recurrence wala bade-akshar function operator ke baad
    # grouping niyam mein phans kar "T guna bracket n minus 2"
    # bolta tha (T(n) = T(n-1) + T(n-2) mein dusra wala), aur
    # T(2n) bracket samet bachta tha. Arg n/x par minus/plus/by
    # ank ya ank-chipka n/x ho to function "of" bolo;
    # A(b+c) distribution guna, x(x+1), 2(x+1) nahi phanste.
    text = re.sub(
        r"(?<![\w.])([A-Z])\(\s*(\d*[nx]|[nx] (?:minus|plus|by) "
        r"\d+)\s*\)", r"\1 of \2", text)
    # Vector wala kone-bracket <1, 2, 3> "chhota hai 1, 2, 3
    # bada hai" bolta tha, jabki ye tulna nahi, vector ke
    # hisse hain. Sirf vector/inner product shabd ke baad aur
    # comma wala roop badlo; a < b wali tulna nahi phansti.
    text = re.sub(
        r"\b(vector|inner product)\s+chhota hai\s+"
        r"([^<>]*,[^<>]*?)\s+bada hai\b", r"\1 \2", text,
        flags=re.I)
    _grp = r"\(([^(),]{1,40}?\b(?:plus|minus|guna|by)\b[^(),]{0,40})\)"
    # Aam (user ke banaye) function call mein operator wala
    # argument ho to bracket bachta tha: add(a - 1, b + 2),
    # add(a / 2, b), add(-x, y), add(a > b, c) vaise ke
    # vaise, aur bina-comma wala add(x - 1) grouping niyam
    # se "add bracket x minus 1" banta tha — jaane-pehchane
    # naam (print/len) pehle se "of" bante the, aam naam
    # nahi. Operator shabd yahan tak ban chuke hote hain,
    # isliye chipke chhote-akshar naam + operator shabd
    # wala bracket "of" bolo; nested call ke liye teen
    # baar. Space wala prose "total (a + b, c)", bade
    # akshar wala "Formula (a - b)", student(s), 2(x - 1)
    # aur (a - b)(c - d) wala asal grouping nahi phanste.
    def _generic_call_repl(match):
        inner = match.group(2).strip()
        if not re.search(r"\b(?:minus|by|plus|guna|"
                         r"bada hai|chhota hai)\b", inner):
            return match.group(0)
        if not re.fullmatch(r"[\w\s,.'\"-]+", inner):
            return match.group(0)
        return match.group(1) + " of " + inner
    # Bade-akshar / CamelCase class constructor bhi waisa
    # hi toota tha: MyClass(x - 1, y), Student(name,
    # age - 1), DataFrame(data - 1, cols), Obj.Method(x - 1)
    # aur kwarg wala MyClass(age = 20 - 1) bracket samet
    # bachte the (CamelCase yahan tak "My Class" ban chuka
    # hota hai). Sirf pakke code sandarbh (barabar/return/
    # dot/of/bracket/comma ke baad ya vaakya-shuru) mein
    # chipka bade-akshar naam "of" bolo; space wala prose
    # "Delhi (a - b, c)", "Formula (a - b)" nahi phansta.
    # Digit wala naam bhi: Class1/MyClass2/ABC1 aur A1/V2
    # (yahan tak "A 1" ban chuka hota hai).
    def _class_call_repl(match):
        inner = match.group(3).strip()
        if not re.search(r"\b(?:minus|by|plus|guna|"
                         r"bada hai|chhota hai)\b", inner):
            return match.group(0)
        if not re.fullmatch(r"[\w\s,.'\"-]+", inner):
            return match.group(0)
        return match.group(1) + match.group(2) + " of " + inner
    for _ in range(3):
        text = re.sub(
            r"(?<![\w.])([a-z_][A-Za-z0-9_]{1,30})"
            r"\(\s*([^()]{1,120}?)\)",
            _generic_call_repl, text)
        text = re.sub(
            r"(^|\bbarabar\s+|\breturn\s+|\bdot\s+|\bof\s+|"
            r"\blist\s+|\btuple\s+|\bset\s+|\bcolon\s+|"
            r"=\s*|[(\[,:;]\s*)"
            r"([A-Z][a-z]+\d*(?: [A-Z][a-z]+\d*){0,3}|"
            r"[A-Z]{1,10}\d*|[A-Z] \d{1,3})"
            r"\(\s*([^()]{1,120}?)\)",
            _class_call_repl, text)
    # Minus wala code call print(x - 1) / len(x - 1) /
    # print(b index ... step minus 1) grouping niyam mein
    # phans kar "print bracket ..." banta tha, jabki plus
    # wala pehle hi "print of ..." ban jata tha. Jaane-
    # pehchane code naam ke baad wala bracket call hai,
    # grouping nahi — "of" bolo. 2(x+1) / (a+b)(a-b) wala
    # asal grouping vaise hi rehta hai.
    text = re.sub(
        r"\b(print|len|sorted|filter|map|max|min|sum|range|"
        r"list|tuple|set|dict|frozenset|enumerate|zip|"
        r"reversed|abs|round|input|any|all|append|sort|"
        r"keys|values|items|get|pop|println|printf|scanf)"
        r"\s*" + _grp, r"\1 of \2", text)
    text = re.sub(r"(?<![A-Za-z])([A-Za-z0-9])\s*" + _grp,
                  r"\1 guna bracket \2", text)
    text = re.sub(_grp + r"\s*(?=\()",
                  r"bracket \1 guna ", text)
    text = re.sub(_grp + r"\s*([A-Za-z0-9])(?![A-Za-z0-9])",
                  r"bracket \1 guna \2", text)
    text = re.sub(_grp + r"(?=\s+(?:square|cube|factorial)\b)",
                  r"bracket \1 ka", text)
    # Aakhri grouping niyam mein bracket se pehle space nahi
    # tha: print(x + y) / add(a + b) / len(x - 1) code call
    # "printbracket" chipak jata tha. Space do; vaakya-shuru
    # wala extra space aakhir mein split-join saaf kar deta hai.
    text = re.sub(_grp, r" bracket \1", text)
    # Bina ank wali compound ikai aakhir tak "kg by m cube" /
    # "N by m square" bachi thi (ank ke saath wali pehle ban
    # jati thi), aur m/s^2 "per second square" bolta tha;
    # ghanatva/dabav/tvaran ki ikai poori aur sahi bolo.
    text = text.replace("metres per second square",
                        "metres per second squared")
    for _bare, _full in (
            (r"kg by m cube", "kilograms per cubic metre"),
            (r"kg by m square", "kilograms per square metre"),
            (r"g by cm cube", "grams per cubic centimetre"),
            (r"N by m square", "newtons per square metre"),
            (r"N by m cube", "newtons per cubic metre"),
            (r"J by kg", "joules per kilogram"),
            (r"W by m square", "watts per square metre"),
            (r"mol by litre", "moles per litre"),
            (r"mol by L", "moles per litre"),
            # Unicode superscript wala roop (kg/m³, g/cm³,
            # m³/s) ank wale roop se alag banta hai: kg pehle
            # kilogram/gram ban chuka hota hai aur ³ "cube"
            # ban jata hai, isliye "kilogram by m cube" upar
            # wale "kg by m cube" se nahi pakda jata tha.
            # Dot wali compound ikai (N·m, J·s, J/kg·K) mein
            # "dot" bachta tha aur J/s, km/L, ₹50/kg mein
            # "by" reh jata tha; sab poore shabdon mein bolo.
            (r"newton dot m square by kg square",
             "newton square metre per square kilogram"),
            (r"newton square metre by kg square",
             "newton square metre per square kilogram"),
            (r"cubic metre by s", "cubic metres per second"),
            (r"kilogram by m cube", "kilograms per cubic metre"),
            (r"gram by cm cube", "grams per cubic centimetre"),
            (r"metre cube by s", "cubic metres per second"),
            (r"metre cube by second", "cubic metres per second"),
            (r"joules per kilogram dot K",
             "joules per kilogram kelvin"),
            (r"joule by mol dot K", "joules per mole kelvin"),
            (r"joule by g degree Celsius",
             "joules per gram degree Celsius"),
            (r"joule by s", "joules per second"),
            (r"joule dot s", "joule second"),
            (r"newton dot m", "newton metre"),
            (r"kilometre by L", "kilometres per litre"),
            (r"rupees by m 2", "rupees per square metre"),
            (r"rupees by kg", "rupees per kilogram"),
            (r"rupees by m", "rupees per metre")):
        text = re.sub(r"\b" + _bare + r"\b", _full, text)
    # Akeli superscript ikai (25 m², 5 m³, 100 cm²) "metre
    # square / metre cube" bolti thi jabki ank wala roop
    # (25 m2, 5 m3) "square metre / cubic metre" bolta hai;
    # dono ek jaise bolo. Upar wali compound ikaiyaan pehle
    # badal chuki hain, isliye ve nahi bigadti.
    for _bare, _full in (
            (r"millimetre square", "square millimetre"),
            (r"centimetre square", "square centimetre"),
            (r"kilometre square", "square kilometre"),
            (r"metre square", "square metre"),
            (r"centimetre cube", "cubic centimetre"),
            (r"metre cube", "cubic metre")):
        text = re.sub(r"\b" + _bare + r"\b", _full, text)
    # Ank ke baad Ω resistance hai, Greek akshar nahi:
    # "10 Ω" ko "10 omega" bolta tha.
    text = re.sub(r"(\d)\s*omega\b", r"\1 ohm", text)
    # Geometry ke bindu-naam chipke bachte the: angle ABC,
    # triangle PQR, line XY, radius OA ko professor ek shabd
    # ki tarah padh sakta hai. Sirf geometry shabd ke baad
    # wala 2-3 bade akshar wala naam alag-alag bolo; RAM/GATE/
    # PIN jaise aam sankshipt nahi phanste.
    text = re.sub(
        r"\b(?i:angle|triangle|line|segment|ray|arc|chord|side|"
        r"diagonal|radius|diameter)\s+([A-Z]{2,3})\b",
        lambda m: m.group(0).rsplit(None, 1)[0] + " "
        + " ".join(m.group(1)), text)
    # Chipka trig/log argument vaise ka vaisa bachta tha:
    # sin2x, sinx, cosy, tan60, sinA, cos2theta, logx ko
    # awaaz ek ajnabee shabd ki tarah padh sakti thi. Sirf
    # ank, aam variable akshar (x/y/z/A/B/C) ya Greek naam
    # chipka ho tab alag karo; sine/cosine/tangent/login/
    # logic/single/cost jaise asal shabd nahi phanste.
    # 2theta/2pi wala ank-Greek chipkaav bhi alag bolo.
    text = re.sub(
        r"\b(sin|cos|tan|cot|sec|cosec)"
        r"(?=\d|[xyzABCXYZ]\b|"
        r"(?:theta|alpha|beta|gamma|pi)\b)",
        r"\1 ", text)
    text = re.sub(r"\blog(?=[xyzABCXYZ]\b)", "log ", text)
    text = re.sub(r"\b(\d)(theta|alpha|beta|gamma|pi)\b",
                  r"\1 \2", text)
    # Function mapping ka colon bachta tha: f: A -> B upar
    # "f: A se B" ban jata tha. Sirf ek-akshar function naam
    # ke baad "X se Y" wala roop ho tab colon ko comma bolo;
    # Note: wala aam colon aur samay 10:30 nahi phanste.
    text = re.sub(r"\b([A-Za-z])\s*:\s+(?=[A-Za-z0-9]+\s+se\b)",
                  r"\1, ", text)
    # Code ke khaali bracket bachte the: solve(), obj.method(),
    # input() awaaz mein rukawat bante the. Sirf naam se chipka
    # khaali () hatao; print(x) jaise bhare bracket vaise hi
    # rahenge (upar jaan-bujh kar nahi chhede gaye).
    text = re.sub(r"\b([A-Za-z_]\w*)\(\s*\)", r"\1", text)
    # Decorator ka @ "at" banta tha: @staticmethod, @property,
    # @app.route('/home') awaaz mein "at staticmethod" sunta
    # tha. Sirf jaane-pehchane decorator naam ya def/class se
    # pehle wala at badlo; email ram at gmail aur meet at 5
    # nahi phanste.
    # Label pehle se likha ho ("decorator @property hai") to
    # "decorator decorator property" dohra banta tha; tab
    # likha label hi rakho, vistaar wala shabd mat jodo.
    text = re.sub(
        r"\b(decorator\s+)at (staticmethod|classmethod|property|"
        r"override|abstractmethod|dataclass|fixture|"
        r"login(?:_| )required)\b",
        r"\1\2", text)
    text = re.sub(
        r"\bat (staticmethod|classmethod|property|override|"
        r"abstractmethod|dataclass|fixture|"
        r"login(?:_| )required)\b",
        r"decorator \1", text)
    text = re.sub(r"\b(decorator\s+)at ([A-Za-z_][\w ]*?) "
                  r"(?=(?:def|class)\b)", r"\1\2 ", text)
    text = re.sub(r"\bat ([A-Za-z_][\w ]*?) (?=(?:def|class)\b)",
                  r"decorator \1 ", text)
    # Naam ke baad label phir likha ho to dohra banta tha:
    # "@property decorator hai" upar "decorator property
    # decorator hai", "@property ek/Python ka/naam ka/wala
    # decorator hai" aur "@property, decorator hai"/
    # "@property (decorator) hai" bhi dohre; aam naam wala
    # "@cache decorator hai", "@app.route decorator hai",
    # "@login_required decorator hai" mein "at" bachta tha.
    # Peeche wala likha label hi rakho, aage wala vistaar
    # wala shabd hatao (jaana-pehchana naam) ya "at" hatao
    # (aam naam) — "property decorator hai", "cache
    # decorator hai" saaf bolta hai. Email "ram at gmail
    # dot com decorator", "meet at 5 decorator", "look at
    # property decorator" aur bina-label wala "decorator
    # property hai" nahi phanste.
    _dec_desc = (r"(?:ek (?:Python )?|Python ka |naam ka |"
                 r"wala )?")
    text = re.sub(
        r"(?<!look )(?<!see )\bdecorator "
        r"(staticmethod|classmethod|property|"
        r"override|abstractmethod|dataclass|fixture|"
        r"login(?:_| )required)(,?)\s+(?:\(\s*)?("
        + _dec_desc + r")decorator\b(?:\s*\))?",
        r"\1\2 \3decorator", text)
    text = re.sub(
        r"(?<!look )(?<!see )\bat "
        r"([A-Za-z_]\w*(?: dot "
        r"(?!(?:com|in|org|net|io|co|edu|gov)\b)"
        r"[A-Za-z_]\w*)+(?: of (?:slash )?[A-Za-z_][\w ]*?)?|"
        r"[A-Za-z_]\w* required|"
        r"(?!(?:home|school|office|college|night|work|"
        r"first|last|least|once|all)\b)[A-Za-z_]\w*)"
        r"(,?)\s+(?:\(\s*)?(" + _dec_desc
        + r")decorator\b(?:\s*\))?",
        r"\1\2 \3decorator", text)
    # Naam hi decorator ho ya naam mein decorator chipka ho
    # (@decorator hai, @my_decorator decorator hai) to
    # "at decorator"/"my decorator decorator" bachta tha;
    # Hindi sandarbh mein naam hi kaafi hai, dohra ek karo.
    text = re.sub(
        r"\bat decorator(?=\s+(?:hai|hain|hota|hoti|ka|ki|"
        r"se|ko|bhi)\b)", "decorator", text)
    text = re.sub(r"\bdecorator decorator\b", "decorator",
                  text)
    # Type annotation colon ko "type" bolo (age: int = 20,
    # def greet(name: str):, data: list[int]); def-colon
    # niyam se pehle, warna colon comma ban jata tha.
    # Note:/Chapter 3: prose head nahi phanste.
    _prose_head = {"note", "chapter", "step", "example",
                   "time", "date", "class", "section",
                   "unit", "topic", "question", "answer"}
    def _annot_repl(match):
        if match.group(1).lower().split()[0] in _prose_head:
            return match.group(0)
        return match.group(1) + " type " + match.group(2)
    text = re.sub(r"\b([A-Za-z_]\w*(?: \d+)?): (int|str|float|bool|"
                  r"list|dict|tuple|set|bytes|bytearray|"
                  r"complex|object|None)\b",
                  _annot_repl, text)
    text = re.sub(r"\b([A-Za-z_]\w*(?: \d+)?): ([A-Z]\w*(?: [A-Z]\w*)?)"
                  r"(?=$|,|\)| [^A-Za-z])",
                  _annot_repl, text)
    # `x: Optional of int = None` / `callback: Callable of
    # int, str, returns bool` mein colon bachta tha, kyunki
    # upar wala niyam "of" wala type nahi pakadta. "of"
    # wala roop code ka pakka sanket hai; Note:/Result:
    # prose head _annot_repl se bachega.
    text = re.sub(r"\b([A-Za-z_]\w*): ((?:[A-Z]\w*|list|dict|"
                  r"tuple|set|frozenset|deque|defaultdict)"
                  r" of [\w]+)",
                  _annot_repl, text)
    # Return annotation wala def bracket/colon samet
    # bachta tha: def fetch(url type str) returns dict ya
    # None: — aam def niyam colon seedha ) ke baad maangta
    # hai. Args ko "of" aur aakhri colon ko comma bolo;
    # khaali args par "of" nahi.
    def _def_returns_repl(match):
        head = match.group(1) + " " + match.group(2)
        args = match.group(3).strip().strip("'\"")
        if args:
            head += " of " + args
        return head + " returns " + match.group(4).strip() + ","
    text = re.sub(r"\b((?:async )?def) ([A-Za-z_]\w*)"
                  r"\(([^()]{0,120})\) returns ([^:\n]{1,80}):",
                  _def_returns_repl, text)
    text = re.sub(r"\btype (list|dict|tuple|set) index ",
                  r"type \1 of ", text)
    # Default/star argument wala def bracket samet bachta tha:
    # def greet(name='Ankit', age=20): / def f(x=5, *args,
    # **kwargs): — saada def add(a, b) pehle hi "of" ban jata
    # tha. Bracket khol kar of bolo, andar ke quote hatao aur
    # akhiri colon comma bane; Note: wala colon nahi phansta.
    def _def_repl(match):
        args = match.group(2).replace("'", "").replace('"', "")
        return "def " + match.group(1) + " of " + args.strip() + ","
    text = re.sub(r"\bdef ([A-Za-z_]\w*)\(([^()]{1,90})\):",
                  _def_repl, text)
    # Saada def bhi colon samet bachta tha (def add of a, b:
    # return...) aur print(f-string Hello name) ka bracket
    # reh jata tha; dono mein colon/bracket comma/of bane.
    text = re.sub(r"\b(def [A-Za-z_]\w*(?: of [^:]{1,90})?):",
                  r"\1,", text)
    # Underscore/camelCase naam tootne se colon bachta tha:
    # def fetch_data(): "def fetch data:", def __init__(self):
    # "def dunder init of self:", class MyClass: "class My
    # Class:". Naam ke kai shabd bhi pakdo; class 10: (ank)
    # aur Note: wala prose colon nahi phansta.
    text = re.sub(r"\b((?:async )?def [A-Za-z][\w ]*?"
                  r"(?: of [^:]{1,90})?):(?=\s|$)", r"\1,", text)
    text = re.sub(r"\b(class [A-Z][\w ]*?(?: of [^:]{1,60})?)"
                  r":(?=\s|$)", r"\1,", text)
    text = re.sub(r"\b([A-Za-z_]\w*)\((f-string [^()]{1,90})\)",
                  r"\1 of \2", text)
    # Code block ka colon bachta tha: lambda x: x + 1, class
    # Student:, try:/except ValueError:/finally:/else:, if x
    # > 5:, for i in range of 5:, while/with wale colon vaise
    # ke vaise rehte the (def wala upar comma ban jata tha).
    # Sirf in code shabdon ke baad wala colon comma bolo;
    # Note:/Chapter 3:/Step 1: wala prose colon, samay 10:30,
    # ratio 3:2 aur class 10: (ank wala) nahi phanste.
    text = re.sub(r"\blambda((?:\s+[A-Za-z_][\w,\s=*]*)?):",
                  lambda m: "lambda" + (m.group(1) or "") + ",",
                  text)
    text = re.sub(r"\bclass ([A-Z]\w*(?: of [^:]{1,60})?):",
                  r"class \1,", text)
    text = re.sub(r"\b(try|finally|else):", r"\1,", text)
    text = re.sub(r"\b(except|elif|if|while|for|with) "
                  r"([^:\n]{1,90}):(?=\s|$)", r"\1 \2,", text)
    # Lambda/nested wala code call bracket samet bachta tha:
    # sorted(data, key=lambda s: len(s)), filter(lambda x:
    # x > 0, nums), students.sort(key=lambda s: s['marks'],
    # reverse=True), print(sorted([3, 1, 2])) aur len(s)
    # (bahuvachan guard mein phansa) vaise ke vaise rehte
    # the. Lambda colon upar comma ban chuka hai, isliye
    # jaane-pehchane code function/method naam ke bache
    # bracket yahan khol kar "of" bolo; nested ke liye teen
    # baar. student(s) bahuvachan, Section 5(a), prose
    # "type (something)" (space wala) nahi phanste.
    text = re.sub(r"\blambda ([A-Za-z_]\w*), \(([^()]{1,60})\)",
                  r"lambda \1, \2", text)
    def _known_call_repl(match):
        inner = match.group(2).replace("'", "").replace('"', "")
        return match.group(1) + " of " + inner.strip()
    for _ in range(3):
        text = re.sub(
            r"\b(sorted|filter|map|max|min|print|len|sum|range|"
            r"list|tuple|set|dict|frozenset|enumerate|zip|"
            r"reversed|abs|"
            r"round|type|str|int|float|input|any|all|join|"
            r"split|append|sort|keys|values|items|get|pop|"
            r"println|printf|scanf)\(\s*([^()]{1,180}?)\)",
            _known_call_repl, text)
    # SQL VALUES ke tuple bracket bachte the: INSERT INTO t
    # VALUES (1, 2), (3, 4) vaise ka vaisa rehta tha. Sirf
    # VALUES ke baad wale ank/quote tuple kholo.
    def _values_repl(match):
        inner = match.group(1).replace("'", "").replace('"', "")
        inner = re.sub(r"\)\s*,\s*\(", "; ", inner)
        return "VALUES " + inner.strip("() ")
    text = re.sub(r"\bVALUES\s+(\([^()]{1,60}\)"
                  r"(?:\s*,\s*\([^()]{1,60}\))*)",
                  _values_repl, text, flags=re.I)
    # SQL column-list bracket bachte the: INSERT INTO users
    # (name, email) VALUES ... aur CREATE TABLE users (id INT
    # PRIMARY KEY, name VARCHAR of 50) mein bracket vaise ke
    # vaise, VARCHAR(50) "VARCHAR of 50" bolta tha (lambai ka
    # matlab gayab). Sirf bade akshar wale SQL keyword pakdo;
    # prose "create table manners", "The table (wooden)" aur
    # akela VARCHAR shabd nahi phanste.
    text = re.sub(r"\b(VARCHAR|NVARCHAR|CHAR) of (\d+)\b",
                  r"\1 \2 characters tak", text)
    text = re.sub(r"\b(DECIMAL|NUMERIC) of (\d+), (\d+)\b",
                  r"\1 kul \2 ank, \3 decimal tak", text)
    text = re.sub(r"\bINSERT INTO ([A-Za-z_]\w*) \(([^()]{1,120})\)",
                  r"INSERT INTO \1, columns \2,", text)
    text = re.sub(r"\bCREATE TABLE (IF NOT EXISTS )?"
                  r"([A-Za-z_]\w*) \(([^()]{1,200})\)",
                  lambda m: "CREATE TABLE "
                  + ("agar na ho to " if m.group(1) else "")
                  + m.group(2) + ", columns " + m.group(3), text)
    # Returns wala annotated def bracket/colon samet
    # bachta tha: def greet(name type str) returns str:
    # — bracket khol kar of, akhiri colon comma.
    text = re.sub(r"\bdef ([A-Za-z_]\w*)\(([^()]{1,90})\)"
                  r" returns ([A-Za-z_]\w*):",
                  r"def \1 of \2, returns \3,", text)
    text = re.sub(r"\b(def [A-Za-z_]\w*(?: of [^:]{1,90})?"
                  r" returns [A-Za-z_]\w*):", r"\1,", text)
    # Ank ke saath wala m³/s aur N·m²/kg² upar wale compound
    # niyam ke baad banta hai ("cubic metre by s", "newton
    # square metre by kg square"), isliye aakhir mein pakdo.
    text = re.sub(r"\bcubic metre\s+by s\b",
                  "cubic metres per second", text)
    text = re.sub(r"\bnewton square metre\s+by kg square\b",
                  "newton square metre per square kilogram", text)
    # Resistor ki value vaise ki vaisi bachti thi: 10k ohm,
    # 4.7k resistor, 1M ohm, 10K "10 kay ohm", 100R resistor.
    # Sirf ohm/resistor/resistance/potentiometer sandarbh mein
    # kilo/mega ohm bolo; class/model wala 10k nahi phansta.
    def _ohm_word(match, prefix):
        tail = match.group(2)
        return (match.group(1) + " " + prefix + " ohm"
                + ("" if tail == "ohm" else " " + tail))
    text = re.sub(r"(\d+(?:\.\d+)?)\s*(?:k|kay)\s+"
                  r"(ohm|resistor|resistance)\b",
                  lambda m: _ohm_word(m, "kilo"), text)
    text = re.sub(r"(\d+(?:\.\d+)?)\s*M\s+"
                  r"(ohm|resistor|resistance)\b",
                  lambda m: _ohm_word(m, "mega"), text)
    text = re.sub(r"\b(resistor|resistance|potentiometer)\s+"
                  r"(\d+(?:\.\d+)?)\s*k\b",
                  r"\1 \2 kilo ohm", text)
    text = re.sub(r"\b(resistor|resistance|potentiometer)\s+"
                  r"(\d+(?:\.\d+)?)\s*M\b",
                  r"\1 \2 mega ohm", text)
    text = re.sub(r"(\d+(?:\.\d+)?)\s*R\s+(resistor|ohm)\b",
                  lambda m: m.group(1) + " ohm"
                  + ("" if m.group(2) == "ohm"
                     else " " + m.group(2)), text)
    # HTTP/2 "H T T P by 2" bolta tha — version bolo.
    text = re.sub(r"\bH T T P by (\d+(?:\.\d+)?)\b",
                  r"H T T P version \1", text)
    # Blood group mein AB-/A- chipka bachta tha aur plus/minus
    # bolta tha; sirf blood sandarbh mein positive/negative.
    # Grade A- aur section B- nahi phanste.
    text = re.sub(r"\b(AB|A|B|O)-(?=\s+blood\b)",
                  r"\1 negative", text)
    text = re.sub(r"\b(blood group (?:AB|A|B|O))-",
                  r"\1 negative", text)
    text = re.sub(r"\b(AB|A|B|O) plus(?=\s+blood\b)",
                  r"\1 positive", text)
    text = re.sub(r"\b(AB|A|B|O) minus(?=\s+blood\b)",
                  r"\1 negative", text)
    text = re.sub(r"\b(blood group (?:AB|A|B|O)) plus\b",
                  r"\1 positive", text)
    text = re.sub(r"\b(blood group (?:AB|A|B|O)) minus\b",
                  r"\1 negative", text)
    # Pata wala r/o "r by o" bolta tha (c/o pehle se care of
    # hai). Bada R/O, ya chhota r/o naam se pehle, hi pakdo —
    # ganit wala r/o x nahi phansta.
    text = re.sub(r"\bR by O\b", "care of", text)
    text = re.sub(r"\br by o(?=\s+[A-Z])", "care of", text)
    # Chhota l wala 5 l/min "litre by min" bachta tha (bada L
    # sahi tha); aakhri safai mein per minute/hour/day bolo.
    for old, new in (("litre by min", "litres per minute"),
                     ("millilitre by min",
                      "millilitres per minute"),
                     ("litre by hr", "litres per hour"),
                     ("litre by day", "litres per day"),
                     ("millilitre by hr",
                      "millilitres per hour")):
        text = text.replace(old, new)
    # Sona/daud wala k alag hai: 24k gold karat, 5k race
    # kilometre; aam ginati wala k/M/B thousand/million/
    # billion, aur ₹10k "10 rupeesk" chipka bachta tha.
    text = re.sub(r"(\d+(?:\.\d+)?)\s*k\s+gold\b",
                  r"\1 karat gold", text)
    text = re.sub(r"(\d+(?:\.\d+)?)\s*k\s+"
                  r"(race|run|marathon)\b",
                  r"\1 kilometre \2", text)
    text = re.sub(r"(\d+(?:\.\d+)?)\s*(rupees|dollars)k\b",
                  r"\1 thousand \2", text)
    _count_nouns = (r"(followers|subscribers|views|likes|"
                    r"rupees|students|users|people|downloads|"
                    r"comments|shares)\b")
    text = re.sub(r"(\d+(?:\.\d+)?)\s*k\s+" + _count_nouns,
                  r"\1 thousand \2", text)
    text = re.sub(r"(\d+(?:\.\d+)?)\s*M\s+" + _count_nouns,
                  r"\1 million \2", text)
    text = re.sub(r"(\d+(?:\.\d+)?)\s*B\s+" + _count_nouns,
                  r"\1 billion \2", text)
    text = re.sub(r"\b(salary|price|budget|cost)\s+"
                  r"(\d+(?:\.\d+)?)k\b",
                  r"\1 \2 thousand", text)
    # Bracket wala operand bhi dohra bolta tha: inverse
    # (A+B)^-1 "inverse bracket A plus B inverse",
    # transpose (A+B)^T, factorial (n+1)! "factorial
    # bracket n plus 1 ka factorial", square/cube
    # (x+1)^2/^3 bhi. Shabd ek baar rakho, "of bracket"
    # bolo; akela (A+B)^-1/(n+1)! aur inverse of
    # bracket... nahi phanste.
    text = re.sub(
        r"\b(inverse|transpose|factorial|square|cube)"
        r"(?:\s+of)?\s+"
        r"(bracket\s+(?!(?:ka|ki|ke|mein|hai)\b)"
        r"[A-Za-z0-9]+"
        r"(?:\s+(?:plus|minus|times|bata|power)\s+"
        r"[A-Za-z0-9]+)*)"
        r"\s+(?:ka\s+)?\1\b",
        r"\1 of \2", text, flags=re.I)
    # determinant/mod/absolute ke baad bracket operand
    # mein "of" gayab tha: determinant (A+B)
    # "determinant bracket A plus B", mod (a-b),
    # absolute (x-2) bhi. det (AB) pehle se sahi hai.
    text = re.sub(r"\bdeterminant\s+(bracket\b)",
                  r"determinant of \1", text, flags=re.I)
    text = re.sub(r"\bmod\s+(bracket\b)", r"mod of \1",
                  text, flags=re.I)
    text = re.sub(r"\babsolute\s+(bracket\b)",
                  r"absolute value of \1", text, flags=re.I)
    # int (x+1) dx / int (x-2) dt aakhir tak "int of x plus 1
    # dx" banta hai (bracket wala spaced-call beech mein chalta
    # hai) — integral ... d x bolo. int of x (dx bina) aur
    # point of b nahi phanste.
    text = re.sub(
        r"\bint\s+of\s+([A-Za-z0-9][A-Za-z0-9 +\-]{0,23}?)"
        r"\s+d([a-z])\b",
        r"integral \1 d \2", text)
    # lim ka Greek target (\pi/\alpha) upar wale niyam se
    # nahi pakda jata tha: "lim x tends to pi", "lim x se
    # alpha", "lim x se - pi" bachte the; 2pi/pi/2 par galat
    # comma ("tends to 2, pi" / "tends to pi, by 2") aur
    # 0^+/0^- par "power plus/minus" aata tha. Bache hue roop
    # aakhir mein saaf karo. Akela subscript lim_n/limsup_n
    # ka matlab n tends to infinity hota hai, wo bhi bolo.
    _greek = (r"(?:pi|alpha|beta|gamma|delta|epsilon|"
              r"theta|lambda|mu|phi|omega|infinity)")
    text = re.sub(r"\blim\s+([A-Za-z])\s+tends to\s+"
                  r"((?:minus\s+)?" + _greek +
                  r"(?:\s+by\s+[0-9]+)?"
                  r"(?:\s+(?:plus|minus) side)?)(?=\s|$)",
                  r"limit, \1 tends to \2, ", text)
    text = re.sub(r"\blim\s+([A-Za-z])\s+se\s+(-\s*)?("
                  + _greek + r")(?=\s|$)",
                  lambda m: "limit, %s tends to %s%s, " % (
                      m.group(1),
                      "minus " if m.group(2) else "",
                      m.group(3)), text)
    text = re.sub(r"(tends to [0-9]+),\s+(pi)\b(?!\s+(?:is|was|are)\b)",
                  r"\1 \2,", text)
    text = re.sub(r"(tends to pi),\s+(by [0-9]+)",
                  r"\1 \2,", text)
    text = re.sub(r"(tends\s+to\s+[0-9]+(?:\.[0-9]+)?)"
                  r"\s*,\s+power\s+(plus|minus)\b",
                  r"\1 \2 side,", text)
    text = re.sub(r"\blimit (superior|inferior)\s+([nkm])"
                  r"(?=\s|$)",
                  r"limit \1, \2 tends to infinity, ", text)
    text = re.sub(r"\blim\s+([nkm])(?=\s|$)",
                  r"limit, \1 tends to infinity, ", text)
    # Em/en dash aur Greek akshar ke baad "space-comma"
    # bachta tha: "Wait — what" -> "Wait , what",
    # "mu , sigma", "alpha , beta"; dash shuruaat/aakhir
    # mein ho to latka comma (", Hello Professor",
    # "Hello Professor ,"), do dash/ellipsis+dash par
    # dohra comma ("Wait, , socho") aur "Note: , important"
    # bhi. Aakhri safai mein viram-chinh shabd se chipka
    # rakho, dohra/latka comma hatao. Sahi comma, ratio
    # 3:2, samay 10:30, Class 10A nahi phanste.
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    text = re.sub(r",(?:\s*,)+", ",", text)
    text = re.sub(r"([:;])\s*,\s*", r"\1 ", text)
    text = re.sub(r",\s*([.!?;:])", r"\1", text)
    text = re.sub(r"^[\s,;:]+", "", text)
    text = re.sub(r"[\s,;:]+$", "", text)
    return " ".join(text.split())


def _trim_for_speech(text, limit=MAX_TEXT_CHARS):
    # Lambai seema par shabd beech mein na kate: aakhri poore shabd
    # tak rakho, taaki professor aadha shabd bolkar na ruke.
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].strip()
    return cut or text[:limit]


def _check_rate_limit(key):
    now = time.time()
    bucket = _rate_buckets.get(key)
    if not bucket or now - bucket[0] > RATE_LIMIT_WINDOW:
        bucket = [now, 0]
        _rate_buckets[key] = bucket
    bucket[1] += 1
    return bucket[1] <= RATE_LIMIT_MAX


async def _synthesize_edge(text, voice_name, timeout=10):
    import edge_tts

    communicate = edge_tts.Communicate(
        text,
        ALLOWED_VOICES[voice_name],
        rate="-8%",
        pitch="-2Hz",
    )
    chunks = []

    async def collect():
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                chunks.append(chunk["data"])

    await asyncio.wait_for(collect(), timeout=timeout)
    audio = b"".join(chunks)
    if not audio:
        raise RuntimeError("Edge TTS returned no audio")
    return audio


def _synthesize_google(text):
    words = text.split()
    chunks = []
    current = ""
    for word in words:
        candidate = (current + " " + word).strip()
        if len(candidate) > 180 and current:
            chunks.append(current)
            current = word
        else:
            current = candidate
    if current:
        chunks.append(current)

    audios = []
    for chunk in chunks:
        url = (
            "https://translate.google.com/translate_tts?ie=UTF-8&client=tw-ob&tl=en-IN&q="
            + urllib.parse.quote(chunk)
        )
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/143.0.0.0 Safari/537.36",
                "Referer": "https://translate.google.com/",
            },
        )
        with urllib.request.urlopen(request, timeout=12) as response:
            audios.append(response.read())
    audio = b"".join(audios)
    if not audio:
        raise RuntimeError("Google TTS returned no audio")
    return audio


def _cacheable(provider):
    # Google fallback ko cache mat karo: Edge ek baar fail ho jaye to
    # fallback awaaz instance ki zindagi bhar chipki rehti thi aur
    # MadhurNeural wapas nahi aati thi. Sirf asli Edge audio cache hoga.
    return provider.startswith("edge-")


def synthesize(text, voice_name):
    # Edge kabhi-kabhi ek baar fail hokar turant theek ho jata hai.
    # Google fallback par jaane se pehle ek chhota retry Madhur awaaz
    # milne ke chance badhata hai; doosri koshish ka timeout chhota hai
    # taaki lesson zyada der na ruke.
    for attempt, timeout in enumerate((10, 8), start=1):
        try:
            audio = asyncio.run(_synthesize_edge(text, voice_name, timeout=timeout))
            return audio, "edge-" + voice_name.lower(), attempt
        except Exception:
            if attempt == 1:
                time.sleep(0.4)
    return _synthesize_google(text), "google-fallback", 2


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._json(200, {"ok": True, "voice": "MadhurNeural"})

    def do_POST(self):
        ip = (self.headers.get("x-forwarded-for") or "").split(",")[0].strip() or "unknown"
        if not _check_rate_limit(ip):
            self._json(429, {"error": "rate_limited"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            body = {}
        text = _trim_for_speech(_clean_for_speech(str(body.get("text") or ""))).strip()
        voice_name = body.get("voice") if body.get("voice") in ALLOWED_VOICES else "MadhurNeural"
        if not text:
            self._json(400, {"error": "text_required"})
            return

        cache_key = voice_name + "|" + text
        cached = _audio_cache.get(cache_key)
        cache_state = "hit" if cached else "miss"
        attempts = 0
        if cached:
            audio, provider = cached
        else:
            try:
                audio, provider, attempts = synthesize(text, voice_name)
            except Exception:
                self._json(502, {"error": "tts_unavailable"})
                return
            if _cacheable(provider):
                _audio_cache[cache_key] = (audio, provider)
                if len(_audio_cache) > CACHE_MAX:
                    _audio_cache.pop(next(iter(_audio_cache)))

        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(len(audio)))
        # Fallback audio browser/CDN mein bhi cache na ho, warna Edge
        # theek hone ke baad bhi purani fallback awaaz bajti rahegi.
        self.send_header(
            "Cache-Control",
            "public, max-age=86400" if _cacheable(provider) else "no-store",
        )
        self.send_header("X-TTS-Provider", provider)
        self.send_header("X-TTS-Cache", cache_state)
        self.send_header("X-TTS-Attempts", str(attempts))
        self.end_headers()
        self.wfile.write(audio)

    def _json(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass
