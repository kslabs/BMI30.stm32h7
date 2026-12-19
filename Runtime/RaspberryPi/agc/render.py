"""Transform the exact previous CM5 source, including its embedded scope and language packs."""
import ast
import json
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
OLD = HERE.parent / "digital_pot"
sys.path.insert(0, str(OLD))
from portal_patch import once, translate_catalogs, LANGUAGES


def text(name, directory=HERE):
    return (directory / name).read_text(encoding="utf-8")


def translations(filename="portal_text.tsv"):
    rows = [line.split("|") for line in text(filename).splitlines()]
    if not all(len(row) == len(LANGUAGES) and all(row) for row in rows):
        raise ValueError("Incomplete translations")
    return rows


def section(directory=HERE):
    parts = []
    for channel, title in ((1,"Upper channel (ADC1)"), (0,"Lower channel (ADC2)")):
        parts.append(text("portal_channel.html", directory).rstrip().replace(
            "WIPER", str(channel)).replace("CHANNEL_LABEL", title))
    return text("portal_section.html", directory).replace("                <!--CHANNEL_ROWS-->", "\n".join(parts))


def portal(raw, old_bundle, bundle):
    src = raw.decode()
    src = once(src, section(OLD), section())
    src = once(src, text("portal_endpoint.py", OLD).split("\n",1)[1].strip(),
               text("portal_endpoint.py").split("\n",1)[1].strip())
    def escaped(s):
        return s.replace("{","{{").replace("}","}}")
    src = once(src, escaped(text("portal_control.js", OLD)), escaped(text("portal_control.js")))
    src = once(src, escaped(text("portal_style.css", OLD)),
               escaped(text("portal_style.css", OLD) + text("portal_style.css")))
    helper = "/project/utilities/bmi30_resumable_update.py"
    src = once(src, old_bundle + helper, bundle + helper)
    return translate_catalogs(src, translations()).encode()


def refresh_controls(raw, old_bundle, bundle):
    """Replace only the controls of an existing AGC portal, including Saved networks."""
    src = raw.decode()
    def replace_block(start, end, body):
        nonlocal src
        left = src.index(start)
        right = src.index(end, left) + len(end)
        src = once(src, src[left:right], body)

    def escaped(name):
        return text(name).replace("{", "{{").replace("}", "}}")

    replace_block('            <section id="digital-pot"', "            </section>\n", section())
    replace_block("(function () {{\n  const box = document.getElementById('digital-pot');",
                  "\n}}());\n", escaped("portal_control.js"))
    replace_block("    #digital-pot{{container-type:", "\n    .sound-volume{{",
                  escaped("portal_style.css") + "    .sound-volume{{")
    replace_block("def portal_digital_pot(", "\n\n\ndef bmi30_usb_origin_allowed(",
                  text("portal_endpoint.py").split("\n", 1)[1].strip() +
                  "\n\n\ndef bmi30_usb_origin_allowed(")
    helper = "/project/utilities/bmi30_resumable_update.py"
    src = once(src, old_bundle + helper, bundle + helper)
    return translate_catalogs(src, translations(), remove=("AGC requires STM32 1.2.66 or later.",)).encode()


def engine(raw):
    src = raw.decode()
    marker = '\t\tnoise_ok = bool(noise_valid)'
    # Both the worker and the synchronous path enter this method once per
    # channel result. No subscriber, status polling or averaging drives AGC.
    src = once(src, marker, marker + """
		pot = getattr(self, "_digital_pot_service", None)
		if pot is not None:
			pot.observe(ch, float(noise_far) if noise_valid else None,
			            source_seq_in if source_seq_in is not None else det_seq)""")
    return src.encode()


def core(raw):
    src = raw.decode()
    src = once(src, '                    "noise_ref0": det_noise_ref0,',
               '                    "agc": self.digital_pot.snapshot(),\n                    "noise_ref0": det_noise_ref0,')
    line = re.search(r"^SERVICE_HTML = (.*)$", src, re.M)
    html = ast.literal_eval(line[1])
    html = scope_markup(html, "function detectorLevelText(", "  let upSnr=Number(det.noise_avg0)")
    html = once(html, "detector:{enabled:!!det.enabled,active:!!det.active,thr0:",
                "detector:{agc:det.agc||{},enabled:!!det.enabled,active:!!det.active,thr0:")
    html = once(html, "7ch minmax(10ch,1fr) 1ch minmax(12ch,1fr) 1ch minmax(10ch,1fr) 1ch 6ch!important",
                SCOPE_GRID)
    html = once(html, "/* Native levels need room for 10-digit products and fractional noise. */",
                ".metric span.det-noise .det-noise-label{display:inline-block!important;text-align:right;font-size:inherit!important}")
    html = once(html, ".metric span.det-noise{width:320px!important}",
                ".metric span.det-noise{width:min(320px,calc(100vw - 92px))!important}")
    catalogs = re.search(r"^  const catalogs = (.*);$", html, re.M)
    data = json.loads(catalogs[1])
    rows = translations() + ["Input level|Вхідний рівень|Nivel de entrada|Eingangspegel|Vstupní úroveň|入力レベル|Niveau d’entrée|Nível de entrada|输入电平|Livello di ingresso|Входной уровень".split("|")]
    for index, code in enumerate(LANGUAGES[1:], 1):
        for row in rows:
            if row[0] in ("Target n", "Input level", "Confirmed gain"):
                data[code][row[0]] = row[index]
    html = once(html, catalogs[1], json.dumps(data, ensure_ascii=False, separators=(",",":")))
    return once(src, line[0], "SERVICE_HTML = " + repr(html)).encode()


SCOPE_GRID = "10ch 7ch 1ch minmax(0,1.15fr) 1ch minmax(0,1fr) 1ch 7ch!important"


def scope_markup(html, functions, readings):
    html = once(html, "#detUpperNoise>*,#detLowerNoise>*{pointer-events:none}",
                ".det-noise [data-tooltip]{cursor:help}")
    i = html.index(functions)
    j = html.index("function ensureDetectorMarkup(", i)
    html = html[:i] + text("scope.js") + html[j:]
    i = html.index(readings)
    j = html.index("  let upSeen=", i)
    html = html[:i] + """  let upNoise=detectorNoiseValues(det,'upper',0,detRunning),loNoise=detectorNoiseValues(det,'lower',1,detRunning);
  let noiseTitle=detectorNoiseDescription(det);
  let upNoiseTitle=noiseTitle+detectorEvidenceDescription(det,'upper',0);
  let loNoiseTitle=noiseTitle+detectorEvidenceDescription(det,'lower',1);
""" + html[j:]
    html = once(html, """  setElHtml(ui.upNoise,upNoise);
  setElHtml(ui.loNoise,loNoise);
  setTooltip(ui.upNoise,upNoiseTitle);
  setTooltip(ui.loNoise,loNoiseTitle);""", """  renderDetectorNoise(ui.upNoise,upNoise,upNoiseTitle);
  renderDetectorNoise(ui.loNoise,loNoise,loNoiseTitle);""")
    catalogs = re.search(r"^  const catalogs = (.*);$", html, re.M)
    data = json.loads(catalogs[1])
    for row in translations("scope_text.tsv"):
        for index, code in enumerate(LANGUAGES[1:], 1):
            data[code][row[0]] = row[index]
    html = once(html, catalogs[1], json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    if SCOPE_GRID in html:
        return html
    return once(html, "</style>", """.metric span.det-noise .det-noise-num{text-align:center}
.metric span.det-noise .det-noise-label{text-align:left}
@media(min-width:1181px){.metric span.det-noise{font-size:11px!important}}
@media(max-width:360px){.metric span.det-noise{font-size:8px!important}}
</style>""")


def refresh_scope(raw):
    """Update just the two readouts in an existing AGC scope."""
    src = raw.decode()
    line = re.search(r"^SERVICE_HTML = (.*)$", src, re.M)
    html = scope_markup(ast.literal_eval(line[1]), "function detectorNoiseHtml(", "  let agc=det.agc||{};")
    html = once(html, "3ch minmax(10ch,1fr) 5ch minmax(10ch,1fr) 8ch!important", SCOPE_GRID)
    return once(src, line[0], "SERVICE_HTML = " + repr(html)).encode()


def refresh_scope_tips(raw):
    """Keep the four-column layout and attach help to individual readouts."""
    src = raw.decode()
    line = re.search(r"^SERVICE_HTML = (.*)$", src, re.M)
    html = scope_markup(ast.literal_eval(line[1]), "function detectorNoiseHtml(", "  let upNoise=detectorNoiseHtml(")
    return once(src, line[0], "SERVICE_HTML = " + repr(html)).encode()
