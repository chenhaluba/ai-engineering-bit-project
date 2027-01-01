"""Brand colours and type for the screens, right to left."""
from __future__ import annotations

import gradio as gr

ORANGE, CREAM, NAVY, GRAY, WHITE = "#F54B1E", "#F5EBE1", "#1E1928", "#8C8282", "#FFFFFF"
LINE = "#DDD0C4"  # a darker tint of the cream
BODY = [gr.themes.Font(name) for name in ("Archivo", "Calibri", "sans-serif")]

CSS = f"""
.gradio-container {{ direction: rtl; max-width: 1180px !important; margin: auto; color: {NAVY}; }}
.gradio-container h1, .gradio-container h3 {{ font-family: Ledger, Georgia, 'Frank Ruehl CLM', David, serif; text-wrap: balance; letter-spacing: -0.01em; line-height: 1.2; }}
.gradio-container h1 {{ font-size: 1.9rem; color: {NAVY}; }}
.gradio-container h3 {{ font-size: 1.2rem; color: {NAVY}; margin-top: 1rem; }}
.gradio-container main {{ width: 100%; max-width: 1180px !important; }}
.prose, .prose * {{ direction: rtl; text-align: right; }}
.prose code {{ direction: ltr; unicode-bidi: isolate; background: {CREAM} !important; color: {NAVY} !important; border: 0 !important; }}
.block.masthead {{ border-bottom: 3px solid {ORANGE}; padding-bottom: 12px; }}
.sign-in {{ align-items: end; }}
.sign-in > * {{ min-width: 140px !important; }}
.sign-in button {{ flex: 0 0 160px; }}
.lead-number {{ font-size: 2.75rem; line-height: 1.05; font-weight: 600; color: {ORANGE}; font-variant-numeric: tabular-nums; unicode-bidi: isolate; }}
.gradio-container .tabs, .gradio-container .tabitem {{ width: 100%; }}
.gradio-container .wrap, .gradio-container .contain {{ width: 100%; }}
@media (max-width: 640px) {{
  .gradio-container .row {{ flex-direction: column; align-items: stretch; }}
  .gradio-container .row > * {{ flex: 1 1 auto !important; width: 100%; min-width: 0 !important; }}
  .lead-number {{ white-space: nowrap; font-size: 2.25rem; }}
}}
.prose p {{ line-height: 1.5; max-width: 72ch; }}
.gradio-container label, .gradio-container label > span, .gradio-container .label-wrap {{ direction: rtl; text-align: right; }}
.gradio-container label > span {{ display: block; width: 100%; }}
.gradio-container [role=radiogroup] label > span, .gradio-container input[type=checkbox] + span {{ width: auto; }}
.gradio-container [data-testid=block-info] {{ display: block; text-align: right; }}
.gradio-container .icon-wrap {{ right: auto !important; left: 12px; }}
.table-scroll {{ overflow-x: auto; max-height: 420px; }}
.rows table {{ width: 100%; border-collapse: collapse; direction: rtl; font-variant-numeric: tabular-nums; }}
.rows th {{ position: sticky; top: 0; background: {ORANGE}; color: {WHITE}; font-weight: 700; font-size: 1.17rem; text-align: right; padding: 8px 12px; border: 0 !important; }}
.rows td {{ text-align: right; padding: 8px 12px; border: 0 !important; border-bottom: 1px solid {LINE} !important; }}
.rows tbody tr:nth-child(even) td {{ background: {CREAM}; }}
::selection {{ background: {CREAM}; }}
:focus-visible {{ outline: 2px solid {ORANGE} !important; outline-offset: 2px; }}
input, textarea {{ caret-color: {ORANGE}; accent-color: {NAVY}; direction: rtl; }}
"""


def theme() -> gr.themes.Base:
    """The same light appearance in both system modes, because the brand defines no dark palette."""
    colours = {
        "body_background_fill": WHITE, "body_text_color": NAVY, "body_text_color_subdued": NAVY, "background_fill_primary": WHITE, "background_fill_secondary": WHITE, "block_background_fill": WHITE,
        "block_label_text_color": NAVY, "block_title_text_color": NAVY, "border_color_primary": LINE, "block_border_color": LINE, "input_background_fill": WHITE, "input_border_color": LINE,
        "input_border_color_focus": ORANGE, "input_placeholder_color": "#6B6262", "button_primary_background_fill": NAVY, "button_primary_background_fill_hover": "#3A3350", "button_primary_text_color": WHITE,
        "button_secondary_background_fill": CREAM, "button_secondary_background_fill_hover": "#EADCCD", "button_secondary_text_color": NAVY, "color_accent": ORANGE, "color_accent_soft": CREAM,
        "checkbox_background_color_selected": NAVY, "checkbox_background_color": WHITE, "checkbox_border_color": GRAY, "checkbox_border_color_selected": NAVY, "checkbox_label_background_fill": WHITE, "checkbox_label_background_fill_selected": CREAM,
        "checkbox_label_text_color_selected": NAVY, "link_text_color": NAVY, "table_even_background_fill": CREAM, "table_odd_background_fill": WHITE}

    base = gr.themes.Base(font=BODY, text_size="md")
    dark = {f"{name}_dark": colour for name, colour in colours.items() if hasattr(base, f"{name}_dark")}

    return base.set(**colours, **dark)
