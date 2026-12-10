"""Render the two README diagrams at desktop and phone widths. Standard library only."""

from html import escape
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Shared copy for both sizes. The phone layouts wrap at narrower columns.
ROLES = (
    (
        "Code reviewer",
        ("One per area group,", "in parallel"),
        ("Findings on", "changed lines"),
    ),
    (
        "Second opinion",
        ("A consequential", "finding is uncertain"),
        ("Confirmed, refuted", "or uncertain"),
    ),
    (
        "Browser tester",
        ("One per database,", "up to two at once"),
        ("Observed behavior", "and evidence"),
    ),
)

STYLE = """
  .sky-start { stop-color: #fafcff }
  .sky-end { stop-color: #e9f1ff }
  .ink-start { stop-color: #173964 }
  .ink-end { stop-color: #101f3e }
  .sheet { fill: url(#sky) }
  .edge { fill: none; stroke: #ccd9eb }
  .ink { fill: url(#ink) }
  .shoal { fill: #c7dbf8 }
  .crest { fill: #1b74f7 }
  .dots { fill: url(#screen) }
  .etch { fill: none; stroke: #8cb8ef; stroke-width: .9; opacity: .55 }
  .glint { fill: none; stroke: #bedfff; stroke-width: 1.7; opacity: 0;
    stroke-linecap: round; stroke-dasharray: .07 1.2 }
  .rule { fill: none; stroke: #d0dcec }
  text { font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif }
  .title, .hub { fill: #132b4f; font-size: 21px; font-weight: 640;
    letter-spacing: -.55px }
  .hub { fill: #fff; font: italic 26.5px Georgia, "Times New Roman", serif;
    letter-spacing: -.65px }
  .row-title { fill: #132b4f; font-size: 18px; font-weight: 640 }
  .body { fill: #344d6d; font-size: 16px }
  .prep { fill: #425b7b; font-size: 15px; font-weight: 520 }
  .night-body { fill: #e2edfc; font-size: 16px }
  .tag { fill: #345d90; font: 600 12px Menlo, Consolas, monospace;
    letter-spacing: .8px }
  .line { fill: none; stroke: #517fb9; stroke-width: 1.5; stroke-linecap: round }
  .line[href="#setup"] { stroke: #9cb7d8; stroke-width: 1.15 }
  .inlet { stroke: #98bef1 }
  .light-text { fill: #f4f8ff }
  .light-meta { fill: #c0d5f0 }
  .station { fill: #f9fbff; stroke: #4677b6; stroke-width: 1.6 }
  .core { fill: #1b74f7 }
  .signal { fill: none; stroke: #166fee; stroke-width: 3; opacity: 0;
    stroke-linecap: round; stroke-dasharray: .14 1.2 }
  .signal.inlet { stroke: #b4e5ff }
  .echo { fill: none; stroke: #5ea4ff; stroke-width: 1; opacity: 0;
    transform-box: fill-box; transform-origin: center }
  @media (prefers-reduced-motion: no-preference) {
    .signal, .glint { animation: travel 9s ease-in-out infinite }
    .echo { animation: arrive 9s ease-out infinite }
  }
  #still:target .signal, #still:target .glint, #still:target .echo {
    animation: none; opacity: 0
  }
  @keyframes travel {
    0% { opacity: 0; stroke-dashoffset: .14 }
    2%, 10% { opacity: 1 }
    13%, 100% { opacity: 0; stroke-dashoffset: -1 }
  }
  @keyframes arrive {
    0% { opacity: 0; transform: scale(.85) }
    1.5% { opacity: .75 }
    12%, 100% { opacity: 0; transform: scale(2.1) }
  }
  @media (prefers-color-scheme: dark) {
    .sky-start { stop-color: #14253b }
    .sky-end { stop-color: #192e49 }
    .shoal { fill: #2e4c74 }
    .ink-start { stop-color: #163862 }
    .ink-end { stop-color: #0b172e }
    .edge, .rule { stroke: #374d69 }
    .title, .row-title { fill: #f5f8ff }
    .body { fill: #d2deef }
    .prep, .tag { fill: #abc5e5 }
    .line { stroke: #7e9fc9 }
    .line[href="#setup"] { stroke: #667f9f }
    .station { fill: #182b44; stroke: #99b8e0 }
    .light-text { fill: #f4f8ff }
    .light-meta { fill: #c0d5f0 }
    .core, .signal { stroke: #a0caff }
    .core { fill: #a0caff }
  }
"""


class Diagram:
    def __init__(self, width, height, title, description):
        self.width = width
        self.height = height
        self.parts = [
            '<svg xmlns="http://www.w3.org/2000/svg" '
            f'width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
            'role="img" aria-labelledby="title desc">',
            f'<title id="title">{escape(title)}</title>',
            f'<desc id="desc">{escape(description)}</desc>',
            f"<style>{STYLE}</style>",
            "<defs>",
            '<linearGradient id="sky" x2="1" y2=".8"><stop class="sky-start"/>'
            '<stop class="sky-end" offset="1"/></linearGradient>',
            '<linearGradient id="ink" x2="1" y2=".3"><stop class="ink-start"/>'
            '<stop class="ink-end" offset="1"/></linearGradient>',
            '<pattern id="screen" width="5" height="5" patternUnits="userSpaceOnUse">'
            '<circle cx="2" cy="2" r=".7" fill="#85b9ff" opacity=".46"/></pattern>',
            f'<clipPath id="frame"><rect width="{width}" height="{height}" '
            'rx="14"/></clipPath>',
        ]
        self.parts.extend(["</defs>", '<g id="still" clip-path="url(#frame)">'])
        self.rect(0, 0, width, height, "sheet")

    def rect(self, x, y, w, h, cls, radius=0):
        self.parts.append(
            f'<rect class="{cls}" x="{x}" y="{y}" width="{w}" '
            f'height="{h}" rx="{radius}"/>'
        )

    def text(self, x, y, content, cls):
        self.parts.append(
            f'<text class="{cls}" x="{x}" y="{y}">{escape(content)}</text>'
        )

    def lines(self, x, y, lines, cls="body", spacing=19):
        for i, line in enumerate(lines):
            self.text(x, y + i * spacing, line, cls)

    def stroke(self, path, cls):
        self.parts.append(f'<path class="{cls}" d="{path}"/>')

    def route(self, name, path, delay, *, inlet=False):
        """The highlight follows the same path as the visible connector."""
        tint = " inlet" if inlet else ""
        self.parts.extend(
            [
                f'<defs><path id="{name}" pathLength="1" d="{path}"/></defs>',
                f'<use href="#{name}" class="line{tint}"/>',
                f'<use href="#{name}" class="signal{tint}" '
                f'style="animation-delay:{delay}s"/>',
            ]
        )

    def station(self, x, y, endpoint=False, arrival=None):
        self.parts.append(f'<circle class="station" cx="{x}" cy="{y}" r="4.2"/>')
        if endpoint:
            self.parts.append(f'<circle class="core" cx="{x}" cy="{y}" r="1.7"/>')
        if arrival is not None:
            self.parts.append(
                f'<circle class="echo" cx="{x}" cy="{y}" r="4.7" '
                f'style="animation-delay:{arrival}s"/>'
            )

    def current(self, path, delay):
        self.parts.append(
            f'<path class="glint" d="{path}" pathLength="1" '
            f'style="animation-delay:{delay}s"/>'
        )

    def write(self, filename):
        self.parts.append("</g>")
        self.rect(0.5, 0.5, self.width - 1, self.height - 1, "edge", 14)
        (HERE / filename).write_text(
            "\n".join([*self.parts, "</svg>", ""]), encoding="utf-8"
        )


def entry_bank(d, phone):
    """Give the first action the ink field. Its blue shore leads into the checkpoint."""
    if phone:
        d.stroke("M0 0H390V99C305 119 185 86 98 104S32 121 0 118Z", "shoal")
        d.stroke("M0 0H390V94C301 114 187 83 95 101S33 116 0 113Z", "crest")
        d.stroke("M0 0H390V91C298 110 186 80 93 98S34 114 0 110Z", "ink")
        d.stroke("M283 0H368Q330 18 283 0Z", "dots")
        d.stroke("M390 79C340 95 315 91 277 88M390 73Q357 87 331 87", "etch")
        d.current("M385 82C306 106 195 76 96 98Q57 108 29 111", 0)
        return

    d.stroke("M0 0H223C197 40 193 77 223 115C195 147 230 198 247 245H0Z", "shoal")
    d.stroke("M0 0H216C193 42 189 79 223 115C190 148 223 201 239 245H0Z", "crest")
    d.stroke("M0 0H211C189 43 185 81 218 115C186 148 216 201 233 245H0Z", "ink")
    d.stroke("M173 0H201C188 26 186 41 188 55C181 38 184 19 173 0Z", "dots")
    d.stroke(
        "M0 226C81 236 151 211 183 161Q195 137 211 119"
        "M0 233C73 242 131 225 163 193M42 239Q111 241 148 218",
        "etch",
    )
    d.current("M4 229C79 238 150 212 180 167Q199 131 218 115", 0)


def specialist_bank(d, phone):
    """The three specialists share one ink field and one dispatch rail."""
    sx = 0.855 if phone else 1
    sy = d.height / 244
    d.parts.append(f'<g transform="scale({sx} {sy})">')
    d.stroke("M0 0H260C229 43 287 70 261 123S238 194 271 244H0Z", "shoal")
    d.stroke("M0 0H252C220 42 280 74 253 123S232 193 264 244H0Z", "crest")
    d.stroke("M0 0H247C215 43 273 74 246 124S228 195 257 244H0Z", "ink")
    d.stroke("M222 0H241C220 38 260 69 250 98C248 60 217 38 222 0Z", "dots")
    d.stroke(
        "M225 0C209 35 244 59 246 88M233 2C219 38 251 63 252 81"
        "M238 133C217 169 218 196 234 223M236 154Q220 193 247 235",
        "etch",
    )
    d.current("M233 4C213 43 259 69 249 107S213 182 245 235", 0.95)
    d.parts.append("</g>")


def workflow(phone):
    d = Diagram(
        390 if phone else 900,
        455 if phone else 245,
        "How a review runs",
        "Columba checks the push and budget, queues the commit, and merges the PR "
        "and its companions in a test checkout. It saves the static checkpoint before "
        "running the change on an anonymized copy and a fresh database. The "
        "controller checks the evidence and posts one GitHub review.",
    )
    entry_bank(d, phone)
    if phone:
        d.text(22, 39, "Verify push and budget", "hub")
        d.lines(
            22,
            66,
            ("Queue the commit. Merge the PR and", "companions in a test checkout."),
            "night-body",
        )
        d.route("entry", "M29 111V147", 1.15)
        d.station(29, 147, endpoint=True, arrival=2.2)
        d.text(48, 153, "Static checkpoint", "row-title")
        d.lines(
            48,
            177,
            ("Save findings and required checks before", "running the PR’s code."),
        )
        d.route("to-copy", "M29 154V201C29 218 40 215 40 237", 2.6)
        d.route("to-fresh", "M29 154V201C29 229 224 200 224 237", 2.6)
        for x, title, lines in [
            (
                40,
                "Anonymized copy",
                ("Does the existing", "installation still work", "after the upgrade?"),
            ),
            (
                224,
                "Fresh database",
                ("Do the modules", "install and pass tests", "from scratch?"),
            ),
        ]:
            d.station(x, 237, arrival=3.65)
            d.text(x - 18, 266, title, "row-title")
            d.lines(x - 18, 290, lines)
        d.route("copy-result", "M40 342C40 371 195 341 195 377", 4.8)
        d.route("fresh-result", "M224 342C224 361 195 359 195 377", 4.8)
        d.station(195, 377, endpoint=True, arrival=5.9)
        d.text(22, 411, "One GitHub review", "row-title")
        d.text(22, 435, "The controller verifies the evidence, then posts.", "prep")
    else:
        d.lines(24, 53, ("Verify push", "and budget"), "hub", spacing=30)
        d.text(24, 122, "Queue the commit.", "night-body")
        d.lines(
            24,
            150,
            ("Merge the PR and", "companions in a", "test checkout."),
            "night-body",
        )
        d.route("entry", "M218 115H248", 1.15)
        d.station(248, 115, endpoint=True, arrival=2.2)
        d.text(261, 121, "Static checkpoint", "row-title")
        d.lines(
            261,
            147,
            ("Save findings and", "required checks before", "running the PR’s code."),
        )
        d.route("to-copy", "M418 115C443 115 433 63 460 63", 2.6)
        d.route("to-fresh", "M418 115C443 115 433 171 460 171", 2.6)
        for y, title, lines in [
            (
                63,
                "Anonymized copy",
                ("Does the existing", "installation still work", "after the upgrade?"),
            ),
            (
                171,
                "Fresh database",
                ("Do the modules install", "and pass tests from scratch?"),
            ),
        ]:
            d.station(460, y, arrival=3.65)
            d.text(474, y + 6, title, "row-title")
            d.lines(474, y + 30, lines)
        d.route("copy-result", "M636 63C683 63 656 115 702 115", 4.8)
        d.route("fresh-result", "M636 171C683 171 656 115 702 115", 4.8)
        d.station(702, 115, endpoint=True, arrival=5.9)
        d.text(715, 121, "One GitHub review", "row-title")
        d.lines(715, 147, ("Verify the evidence,", "then post the findings."))
    d.write("review-flight" + ("-phone" if phone else "") + ".svg")


def agents(phone):
    d = Diagram(
        390 if phone else 900,
        344 if phone else 244,
        "How the orchestrator delegates",
        "One orchestrator calls specialists through Claude Code’s Task tool. "
        "Each specialist returns a finding or evidence to the same review.",
    )
    specialist_bank(d, phone)
    if phone:
        d.text(22, 44, "Orchestrator", "hub")
        d.lines(
            224,
            25,
            ("Calls specialists", "through Claude Code’s", "Task tool."),
            "prep",
        )
        d.text(42, 85, "SPECIALIST", "tag light-meta")
        d.text(240, 85, "RETURNS", "tag")
        for i, (role, condition, reply) in enumerate(ROLES):
            y = 117 + i * 83
            d.route(
                f"call-{i}",
                f"M24 56V{y - 12}Q24 {y - 5} 33 {y - 5}",
                i * 2.25,
                inlet=True,
            )
            d.station(33, y - 5, arrival=i * 2.25 + 1.08)
            d.text(44, y, role, "row-title light-text")
            d.lines(44, y + 23, condition, "prep light-meta")
            d.lines(240, y + 9, reply)
            if i < 2:
                d.stroke(f"M240 {y + 54}H369", "rule")
    else:
        d.text(27, 47, "Orchestrator", "hub")
        d.text(286, 45, "Calls specialists through Claude Code’s Task tool.", "body")
        for x, label in [
            (65, "SPECIALIST"),
            (286, "WHEN CALLED"),
            (618, "RETURNS TO ORCHESTRATOR"),
        ]:
            d.text(x, 91, label, "tag light-meta" if label == "SPECIALIST" else "tag")
        for i, (role, condition, reply) in enumerate(ROLES):
            y = 124 + i * 48
            d.route(
                f"call-{i}",
                f"M38 61V{y - 15}Q38 {y - 6} 52 {y - 6}",
                i * 2.25,
                inlet=True,
            )
            d.station(52, y - 6, arrival=i * 2.25 + 1.08)
            d.text(66, y, role, "row-title light-text")
            d.text(286, y, " ".join(condition), "body")
            d.text(618, y, " ".join(reply), "body")
            if i < 2:
                d.stroke(f"M286 {y + 19}H873", "rule")
    d.write("review-team" + ("-phone" if phone else "") + ".svg")


if __name__ == "__main__":
    for phone_layout in (False, True):
        workflow(phone_layout)
        agents(phone_layout)
