"""Plain event data rendered as Telegram's supported HTML."""
from dataclasses import dataclass
from html import escape

from .i18n import T, get_lang, relang

MAX_MESSAGE = 4000


def _text(value: str, limit: int) -> str:
    value = relang(value, get_lang()).strip()
    return escape(value if len(value) <= limit else value[:limit - 1].rstrip() + "…", quote=False)


@dataclass(frozen=True, slots=True)
class ShareCard:
    """Export-only content assembled from shareable fields by the event producer."""

    title: str
    fields: tuple[tuple[str, str], ...]
    sample: bool = False


@dataclass(frozen=True, slots=True)
class TelegramCard:
    title: str
    fields: tuple[tuple[str, str], ...] = ()
    notes: tuple[str, ...] = ()
    context: str = ""
    share: ShareCard | None = None
    actions: tuple[tuple[str, str], ...] = ()

    def render_rich(self, *, sold_at: str = "") -> dict[str, str]:
        """Build an InputRichMessage with client-rendered, selectable table cells."""
        sections = [f"<h2>{_text(self.title, 180)}</h2>"]
        rows = []
        for label, value in self.fields:
            if not value:
                continue
            heading, detail = _text(label, 45), _text(value, 500)
            if sold_at:
                heading, detail = f"<s>{heading}</s>", f"<s>{detail}</s>"
            rows.append(f"<tr><td valign=\"top\"><b>{heading}</b></td><td>{detail}</td></tr>")
        if rows:
            sections.append("<table bordered striped compact>" + "".join(rows) + "</table>")
        notes = []
        for note in self.notes:
            if note:
                text = _text(note, 1800).replace("\n", "<br>")
                if sold_at:
                    text = f"<s>{text}</s>"
                notes.append(f"<p>{text}</p>")
        if notes:
            expanded = sum(len(note) for note in notes) > 320
            if expanded:
                sections.append("<details><summary>" + _text(T("详情"), 45) + "</summary>" + "".join(notes) + "</details>")
            elif rows:
                sections.append("<blockquote>" + "".join(notes) + "</blockquote>")
            else:
                sections.extend(notes)
        if self.context:
            sections.append("<footer>" + _text(self.context, 220).replace("\n", "<br>") + "</footer>")
        if sold_at:
            sections.append(f"<footer>{_text(T('售罄时间：{0}', sold_at), 120)}</footer>")
        return {"html": "\n".join(sections)}

    def render(self, *, link: str | None = None, link_label: str = "", sold_at: str = "") -> str:
        heading = f"<b>{_text(self.title, 180)}</b>"
        separator = escape(T("："), quote=False)
        rows = [
            f"<b>{_text(label, 45)}</b>{separator}{_text(value, 500)}"
            for label, value in self.fields if value
        ]
        notes = [_text(note, 1800) for note in self.notes if note]
        if notes:
            if rows:
                rows.append("")
            rows.extend(notes)
        if sold_at:
            rows = [f"<s>{row}</s>" if row else "" for row in rows]
        footer = []
        if self.context:
            footer.append(f"<i>{_text(self.context, 220)}</i>")
        if sold_at:
            footer.append(_text(T("售罄时间：{0}", sold_at), 120))
        if link and link_label:
            href = escape(link, quote=True)
            if href.startswith(("https://", "http://")) and len(href) < 1500:
                footer.append(f'<a href="{href}">{_text(link_label, 100)}</a>')
        tail = "\n\n" + "\n".join(footer) if footer else ""
        available = MAX_MESSAGE - len(heading) - len(tail) - 5
        body = []
        for row in rows:
            if len(row) > available:
                body.append("…")
                break
            available -= len(row) + 1
            body.append(row)
        return heading + ("\n\n" + "\n".join(body) if body else "") + tail
