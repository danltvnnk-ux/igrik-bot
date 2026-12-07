from io import BytesIO
from PIL import Image, ImageDraw, ImageFont


def _load_font(size: int, bold: bool = False):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def _rounded_rect(draw: ImageDraw.ImageDraw, xy, radius: int, fill):
    draw.rounded_rectangle(xy, radius=radius, fill=fill)


def render_widget_png(data: dict) -> bytes:
    width, height = 960, 440
    bg_color = (18, 18, 20, 255)
    card_color = (28, 28, 31, 255)
    panel_color = (37, 37, 41, 255)
    text_main = (242, 242, 247, 255)
    text_muted = (152, 152, 159, 255)
    accent_green = (52, 199, 89, 255)

    img = Image.new("RGBA", (width, height), bg_color)
    draw = ImageDraw.Draw(img)

    # Основная карточка
    _rounded_rect(draw, (16, 16, width - 16, height - 16), radius=36, fill=card_color)

    # Правый блок "ДАЛЬШЕ"
    right_x0 = 565
    _rounded_rect(draw, (right_x0, 40, width - 36, height - 40), radius=26, fill=panel_color)

    meta = data.get("meta") or {}
    lessons = meta.get("lessons") or []
    status_text = str(data.get("status") or "").upper()
    day_text = str(meta.get("day") or "").upper()
    next_text = str(data.get("next") or "")

    f_status = _load_font(20, bold=True)
    f_title = _load_font(44, bold=True)
    f_sub = _load_font(24, bold=False)
    f_time = _load_font(38, bold=True)
    f_small = _load_font(20, bold=False)
    f_panel_title = _load_font(20, bold=True)
    f_lesson_subj = _load_font(23, bold=True)
    f_lesson_time = _load_font(19, bold=False)

    # Верхняя строка: статус + день
    top_line = f"{status_text} · {day_text}" if status_text and day_text else (status_text or day_text)
    draw.text((44, 42), top_line, font=f_status, fill=text_muted)

    # Основной блок слева
    if lessons:
        first = lessons[0]
        main_subject = str(first.get("subject") or data.get("current") or "Расписание")
        main_label = str(first.get("label") or "").upper()
        start_t = str(first.get("start") or "")
        end_t = str(first.get("end") or "")
        time_range = f"{start_t} – {end_t}" if start_t and end_t else (start_t or end_t)
    else:
        main_subject = str(data.get("current") or "Нет данных")
        main_label = ""
        time_range = ""

    draw.text((44, 92), main_subject[:20], font=f_title, fill=text_main)
    if main_label:
        draw.text((44, 150), main_label, font=f_sub, fill=text_muted)

    if time_range:
        draw.text((44, 214), time_range, font=f_time, fill=text_main)

    # Нижняя строка слева
    if next_text:
        draw.text((44, 286), next_text[:42], font=f_small, fill=text_muted)

    # Индикаторы внизу слева
    dot_y = 342
    for i in range(4):
        c = accent_green if i == 0 else (80, 80, 86, 255)
        cx = 52 + i * 24
        draw.ellipse((cx - 6, dot_y - 6, cx + 6, dot_y + 6), fill=c)

    # Правая колонка: ДАЛЬШЕ
    draw.text((right_x0 + 24, 60), "ДАЛЬШЕ", font=f_panel_title, fill=text_muted)

    y_cursor = 104
    upcoming = lessons[1:4] if len(lessons) > 1 else lessons[:3]
    if upcoming:
        for item in upcoming:
            if y_cursor > height - 95:
                break
            subj = str(item.get("subject") or "")[:16]
            lbl = str(item.get("label") or "")
            st = str(item.get("start") or "")
            en = str(item.get("end") or "")
            slot = f"{st}–{en} · {lbl}".strip(" ·")

            draw.text((right_x0 + 24, y_cursor), subj, font=f_lesson_subj, fill=text_main)
            draw.text((right_x0 + 24, y_cursor + 28), slot, font=f_lesson_time, fill=text_muted)
            y_cursor += 72
    else:
        draw.text((right_x0 + 24, 112), "Больше пар нет", font=f_lesson_time, fill=text_muted)

    out = BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()
