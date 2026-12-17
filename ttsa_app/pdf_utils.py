"""Professional PDF generation for tournament documents (reportlab)."""

import io
import os
import re
from datetime import datetime

from django.http import HttpResponse
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    Image as RLImage,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

# Brand palette
INK = colors.HexColor('#0F172A')       # slate-900
MUTED = colors.HexColor('#64748B')     # slate-500
BRAND = colors.HexColor('#312E81')     # indigo-900
ACCENT = colors.HexColor('#F97316')    # orange-500
ROW_ALT = colors.HexColor('#F8FAFC')   # slate-50
GRID = colors.HexColor('#E2E8F0')      # slate-200
WHITE = colors.white

_STYLES = {}


def _style(name, **kwargs):
    if name not in _STYLES:
        base = dict(fontName='Helvetica', fontSize=9, leading=12, textColor=INK)
        base.update(kwargs)
        _STYLES[name] = ParagraphStyle(name, **base)
    return _STYLES[name]


def _logo_flowable(academy_settings, height=14 * mm):
    """Return a logo image flowable, or None if unavailable."""
    logo = getattr(academy_settings, 'logo', None)
    if not logo:
        return None
    try:
        path = logo.path if hasattr(logo, 'path') else None
        if not path or not os.path.exists(path):
            return None
        img = RLImage(path)
        ratio = img.imageHeight / img.imageWidth if img.imageWidth else 1
        img.drawWidth = height / ratio
        img.drawHeight = height
        img.hAlign = 'LEFT'
        return img
    except Exception:
        return None


def _header(tournament, academy_settings, doc_title):
    """Branded document header: logo + academy name, title, meta line."""
    story = []
    name = getattr(academy_settings, 'academy_name', None) or 'TTSA Chess Academy'

    logo = _logo_flowable(academy_settings)
    if logo is not None:
        story.append(logo)
        story.append(Spacer(1, 2 * mm))

    story.append(Paragraph(name.upper(), _style(
        'academy', fontName='Helvetica-Bold', fontSize=13, textColor=BRAND,
        alignment=TA_CENTER, spaceAfter=1 * mm)))
    story.append(Paragraph(doc_title.upper(), _style(
        'doctitle', fontName='Helvetica-Bold', fontSize=17, textColor=INK,
        alignment=TA_CENTER, spaceAfter=1.5 * mm)))

    meta_parts = []
    if tournament is not None:
        if getattr(tournament, 'venue', None):
            meta_parts.append(f"Venue: {tournament.venue}")
        start = getattr(tournament, 'start_date', None)
        if start:
            meta_parts.append(f"Date: {start.strftime('%b %d, %Y %H:%M')}")
        fmt = getattr(tournament, 'get_format_display', None)
        if callable(fmt):
            meta_parts.append(f"Format: {fmt()}")
        rounds = getattr(tournament, 'rounds', None)
        if rounds:
            meta_parts.append(f"Rounds: {rounds}")
    if meta_parts:
        story.append(Paragraph('  |  '.join(meta_parts), _style(
            'meta', fontSize=8.5, textColor=MUTED, alignment=TA_CENTER,
            spaceAfter=4 * mm)))

    # Accent rule
    story.append(Table([['']], colWidths=[170 * mm], rowHeights=[1.2 * mm],
                       style=TableStyle([('BACKGROUND', (0, 0), (-1, -1), ACCENT)])))
    story.append(Spacer(1, 4 * mm))
    return story


def _table(data, col_widths, font_size=8.5):
    """Build a professional table: dark header, alternating rows, light grid."""
    ncols = len(data[0])

    t = Table(data, colWidths=col_widths, repeatRows=1, hAlign='LEFT')
    style = [
        ('BACKGROUND', (0, 0), (-1, 0), BRAND),
        ('TEXTCOLOR', (0, 0), (-1, 0), WHITE),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), font_size),
        ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 1), (-1, -1), font_size),
        ('TEXTCOLOR', (0, 1), (-1, -1), INK),
        ('GRID', (0, 0), (-1, -1), 0.4, GRID),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [WHITE, ROW_ALT]),
    ]
    t.setStyle(TableStyle(style))
    return t


def _cell(text, bold=False, center=False, muted=False):
    if text is None or text == '':
        text = '—'
    size = 8.5
    if bold:
        return Paragraph(str(text).upper(), _style(
            'cellb', fontName='Helvetica-Bold', fontSize=size,
            textColor=INK, alignment=TA_CENTER if center else TA_LEFT))
    return Paragraph(str(text), _style(
        'cell', fontSize=size,
        textColor=MUTED if muted else INK,
        alignment=TA_CENTER if center else TA_LEFT))


def _pdf_response(elements, filename, landscape_mode=False):
    buf = io.BytesIO()
    pagesize = landscape(A4) if landscape_mode else A4
    doc = SimpleDocTemplate(
        buf, pagesize=pagesize,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=16 * mm, bottomMargin=16 * mm,
        title=filename,
    )
    doc.build(elements, onFirstPage=_page_deco, onLaterPages=_page_deco)
    response = HttpResponse(buf.getvalue(), content_type='application/pdf')
    safe = re.sub(r'[^A-Za-z0-9_.-]+', '-', filename).strip('-') or 'document'
    response['Content-Disposition'] = f'inline; filename="{safe}.pdf"'
    return response


def _page_deco(canvas, doc):
    """Footer with page numbers and brand accent."""
    canvas.saveState()
    width, height = doc.pagesize
    canvas.setStrokeColor(GRID)
    canvas.setLineWidth(0.5)
    canvas.line(18 * mm, 12 * mm, width - 18 * mm, 12 * mm)
    canvas.setFont('Helvetica', 7.5)
    canvas.setFillColor(MUTED)
    canvas.drawString(18 * mm, 8 * mm, 'TTSA Chess Academy')
    canvas.drawRightString(width - 18 * mm, 8 * mm, f'Page {doc.page}')
    canvas.restoreState()


def tournament_pairings_pdf(tournament, round_data, academy_settings):
    """Pairings sheet PDF — one table per round."""
    elements = _header(tournament, academy_settings, 'Tournament Pairings')
    for rd in round_data:
        elements.append(Paragraph(
            f'Round {rd["round_number"]}',
            _style('roundhead', fontName='Helvetica-Bold', fontSize=11,
                   textColor=BRAND, spaceBefore=3 * mm, spaceAfter=2 * mm)))
        data = [
            [_cell('Board', bold=True, center=True),
             _cell('White', bold=True),
             _cell('Black', bold=True),
             _cell('Result', bold=True, center=True)],
        ]
        for g in rd['games']:
            white = g.white_player.player_name.upper()
            if getattr(g.white_player, 'rating', None):
                white += f" ({g.white_player.rating})"
            black = 'BYE' if not g.black_player else g.black_player.player_name.upper()
            if g.black_player and getattr(g.black_player, 'rating', None):
                black += f" ({g.black_player.rating})"
            result = g.result or '—'
            data.append([
                _cell(g.board_number, center=True),
                _cell(white),
                _cell(black),
                _cell(result, center=True, bold=True),
            ])
        elements.append(_table(data, [20 * mm, 70 * mm, 70 * mm, 25 * mm]))
        elements.append(Spacer(1, 4 * mm))
    if not round_data:
        elements.append(Paragraph('No pairings available.', _style('empty')))
    slug = (tournament.name or 'tournament').replace(' ', '-')[:40]
    return _pdf_response(elements, f'{slug}-pairings')


def tournament_standings_pdf(tournament, standings, round_number, academy_settings):
    """Standings PDF — landscape for the wide table."""
    title = 'Tournament Standings'
    if round_number:
        title += f' — After Round {round_number}'
    elements = _header(tournament, academy_settings, title)

    if standings:
        data = [[
            _cell('Rank', bold=True, center=True),
            _cell('Player', bold=True),
            _cell('Team', bold=True),
            _cell('Rating', bold=True, center=True),
            _cell('Pts', bold=True, center=True),
            _cell('GP', bold=True, center=True),
            _cell('W', bold=True, center=True),
            _cell('D', bold=True, center=True),
            _cell('L', bold=True, center=True),
            _cell('Buchholz', bold=True, center=True),
            _cell('S-B', bold=True, center=True),
        ]]
        for s in standings:
            data.append([
                _cell(s['rank'], center=True, bold=True),
                _cell(s['player'].player_name.upper()),
                _cell(s.get('team_first_word') or '—'),
                _cell(s['player'].rating or '—', center=True),
                _cell(f"{s['points']:.1f}", center=True, bold=True),
                _cell(s['games_played'], center=True),
                _cell(s['wins'], center=True),
                _cell(s['draws'], center=True),
                _cell(s['losses'], center=True),
                _cell(f"{s['buchholz']:.2f}", center=True),
                _cell(f"{s['sonneborn_berger']:.2f}", center=True),
            ])
        # landscape A4 usable width ~ 274mm
        elements.append(_table(
            data,
            [14 * mm, 55 * mm, 30 * mm, 20 * mm, 18 * mm, 14 * mm,
             12 * mm, 12 * mm, 12 * mm, 22 * mm, 22 * mm],
            font_size=8))
    else:
        elements.append(Paragraph(
            'No standings available yet. Submit a round to calculate standings.',
            _style('empty')))
    slug = (tournament.name or 'tournament').replace(' ', '-')[:40]
    return _pdf_response(elements, f'{slug}-standings', landscape_mode=True)


def tournament_players_pdf(tournament, players, academy_settings):
    """Registered players PDF."""
    elements = _header(tournament, academy_settings, 'Tournament Players')

    data = [[
        _cell('#', bold=True, center=True),
        _cell('Player Name', bold=True),
        _cell('Team', bold=True),
        _cell('Phone', bold=True),
        _cell('Rating', bold=True, center=True),
        _cell('Category', bold=True),
    ]]
    for i, p in enumerate(players, 1):
        team = p.team.team_name.upper() if getattr(p, 'team', None) else '—'
        data.append([
            _cell(i, center=True),
            _cell(p.player_name.upper()),
            _cell(team),
            _cell(getattr(p, 'phone', None) or '—', center=True),
            _cell(p.rating or '—', center=True),
            _cell(p.get_category_display().title() if hasattr(p, 'get_category_display') else '—'),
        ])
    elements.append(_table(
        data,
        [12 * mm, 70 * mm, 45 * mm, 35 * mm, 22 * mm, 36 * mm],
        ))
    elements.append(Spacer(1, 3 * mm))
    elements.append(Paragraph(
        f'Total registered players: {len(players)}',
        _style('count', fontSize=9, textColor=MUTED)))
    slug = (tournament.name or 'tournament').replace(' ', '-')[:40]
    return _pdf_response(elements, f'{slug}-players')
