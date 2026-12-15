import datetime
import io
from xml.sax.saxutils import escape

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


def parse_hora_virada(hora_str):
    """Converte uma string 'HH:MM' em datetime.time; retorna 00:00 como fallback."""
    if not hora_str:
        return datetime.time(0, 0)
    try:
        parts = str(hora_str).strip().split(':')
        if len(parts) >= 2:
            hh, mm = int(parts[0]), int(parts[1])
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                return datetime.time(hh, mm)
    except Exception:
        pass
    return datetime.time(0, 0)


def calcular_data_logica(dt_marcacao, hora_virada):
    """
    Atribui a marcação ao dia anterior quando hora_virada > 00:00
    e o horário da batida for estritamente menor que hora_virada.
    """
    if hora_virada and hora_virada > datetime.time(0, 0) and dt_marcacao.time() < hora_virada:
        return (dt_marcacao - datetime.timedelta(days=1)).date()
    return dt_marcacao.date()


def agrupar_espelho_manual(registros, data_inicio, data_fim):
    """
    Agrupa registros de ponto por (Matricula, data_logica), aplicando a regra de
    virada de dia de cada horário e expandindo dinamicamente Entrada/Saída 1..N.
    """
    grupos = {}

    for r in registros:
        try:
            ano = int(r['Ano'])
            mes = int(r['Mes'])
            dia = int(r['Dia'])
            hora = int(r['Hora'])
            minuto = int(r['Minuto'])
            dt_real = datetime.datetime(ano, mes, dia, hora, minuto)
        except Exception:
            continue

        hora_virada = parse_hora_virada(r.get('HoraVirada'))
        data_logica = calcular_data_logica(dt_real, hora_virada)

        if data_logica < data_inicio or data_logica > data_fim:
            continue

        matricula = str(r.get('Matricula') or '').strip()
        nome = str(r.get('Nome') or '').strip()
        horario = str(r.get('Horario') or '').strip()
        key = (matricula, data_logica)

        if key not in grupos:
            grupos[key] = {
                'Matricula': matricula,
                'Nome': nome,
                'Horario': horario,
                'DataLogica': data_logica,
                'batidas': [],
            }
        else:
            if not grupos[key]['Nome'] and nome:
                grupos[key]['Nome'] = nome
            if not grupos[key]['Horario'] and horario:
                grupos[key]['Horario'] = horario

        grupos[key]['batidas'].append(dt_real)

    max_batidas = 0
    for grupo in grupos.values():
        grupo['batidas'].sort()
        if len(grupo['batidas']) > max_batidas:
            max_batidas = len(grupo['batidas'])

    num_pares = max(1, (max_batidas + 1) // 2)
    colunas_batidas = []
    for i in range(1, num_pares + 1):
        colunas_batidas.append(f'Entrada {i}')
        colunas_batidas.append(f'Saída {i}')

    ordered_groups = sorted(
        grupos.values(),
        key=lambda g: (g['Nome'].upper(), g['Matricula'], g['DataLogica'])
    )

    rows = []
    for g in ordered_groups:
        batidas_fmt = [dt.strftime('%H:%M') for dt in g['batidas']]
        row = {
            'Matricula': g['Matricula'],
            'Nome': g['Nome'],
            'Horario': g['Horario'],
            'Data': g['DataLogica'].strftime('%d/%m/%Y'),
            'DataISO': g['DataLogica'].strftime('%Y-%m-%d'),
            'Batidas': batidas_fmt,
        }
        for i in range(1, num_pares + 1):
            idx_e = (i - 1) * 2
            idx_s = idx_e + 1
            row[f'Entrada {i}'] = batidas_fmt[idx_e] if idx_e < len(batidas_fmt) else ''
            row[f'Saída {i}'] = batidas_fmt[idx_s] if idx_s < len(batidas_fmt) else ''
        rows.append(row)

    return {
        'rows': rows,
        'num_pares': num_pares,
        'colunas_batidas': colunas_batidas,
    }


def _build_punch_headers(num_pares, upper=False):
    headers = []
    for i in range(1, max(1, int(num_pares or 1)) + 1):
        if upper:
            headers.append((f'Entrada {i}', f'ENTRADA {i}'))
            headers.append((f'Saída {i}', f'SAÍDA {i}'))
        else:
            headers.append((f'Entrada {i}', f'Entrada {i}'))
            headers.append((f'Saída {i}', f'Saída {i}'))
    return headers


def gerar_excel_espelho_manual(rows, num_pares):
    """Gera arquivo Excel (.xlsx) formatado para o Espelho Manual."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Espelho Manual'

    punch_cols = _build_punch_headers(num_pares, upper=True)
    headers = ['MATRICULA', 'NOME', 'HORÁRIO', 'DATA'] + [label for _, label in punch_cols]
    keys = ['Matricula', 'Nome', 'Horario', 'Data'] + [key for key, _ in punch_cols]

    ws.append(headers)

    header_fill = PatternFill(start_color='1E3A8A', end_color='1E3A8A', fill_type='solid')
    header_font = Font(name='Calibri', size=11, bold=True, color='FFFFFF')
    zebra_fill = PatternFill(start_color='F8FAFC', end_color='F8FAFC', fill_type='solid')
    body_font = Font(name='Calibri', size=10, color='0F172A')
    thin_side = Side(style='thin', color='CBD5E1')
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = border
    ws.row_dimensions[1].height = 24

    for row_idx, item in enumerate(rows, start=2):
        values = [item.get(k, '') for k in keys]
        ws.append(values)
        for col_idx, k in enumerate(keys, start=1):
            cell = ws.cell(row=row_idx, column=col_idx)
            cell.font = body_font
            cell.border = border
            if row_idx % 2 == 1:
                cell.fill = zebra_fill
            if k in ('Nome', 'Horario'):
                cell.alignment = Alignment(horizontal='left', vertical='center')
            else:
                cell.alignment = Alignment(horizontal='center', vertical='center')
        ws.row_dimensions[row_idx].height = 20

    for col_idx, header_text in enumerate(headers, start=1):
        max_len = len(str(header_text))
        for r_idx in range(2, len(rows) + 2):
            val = ws.cell(row=r_idx, column=col_idx).value
            if val is not None:
                max_len = max(max_len, len(str(val)))
        width = min(max(max_len + 4, 12), 65)
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    ws.freeze_panes = 'A2'
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(rows) + 1}"

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return output


def gerar_pdf_espelho_manual(rows, num_pares, periodo_str='', emissao_str=''):
    """Gera arquivo PDF (.pdf) em paisagem com tabela contínua do Espelho Manual."""
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=24,
        rightMargin=24,
        topMargin=24,
        bottomMargin=24,
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'EspelhoTitle',
        parent=styles['Title'],
        fontName='Helvetica-Bold',
        fontSize=14,
        leading=18,
        textColor=colors.HexColor('#1E3A8A'),
        spaceAfter=4,
    )
    subtitle_style = ParagraphStyle(
        'EspelhoSubtitle',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor('#475569'),
        alignment=1,
        spaceAfter=10,
    )
    header_cell_style = ParagraphStyle(
        'EspelhoHeaderCell',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=7.5,
        leading=9.5,
        textColor=colors.whitesmoke,
        alignment=1,
    )
    cell_center_style = ParagraphStyle(
        'EspelhoCellCenter',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=7.2,
        leading=9,
        alignment=1,
    )
    cell_left_style = ParagraphStyle(
        'EspelhoCellLeft',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=7.2,
        leading=9,
        alignment=0,
    )

    elements = [Paragraph('Espelho Manual de Ponto', title_style)]
    meta_parts = []
    if periodo_str:
        meta_parts.append(f'Período: {escape(periodo_str)}')
    if emissao_str:
        meta_parts.append(f'Emitido em: {escape(emissao_str)}')
    meta_parts.append(f'Total de registros: {len(rows)}')
    elements.append(Paragraph(' | '.join(meta_parts), subtitle_style))
    elements.append(Spacer(1, 4))

    num_pares_int = max(1, int(num_pares or 1))
    punch_cols = _build_punch_headers(num_pares_int, upper=False)

    # Largura útil em landscape A4 (~841.89 - 48 = 793.89 pt)
    available_width = landscape(A4)[0] - 48.0
    col_defs = [
        ('Matricula', 'Matrícula', 68.0, cell_center_style),
        ('Nome', 'Nome', 155.0, cell_left_style),
        ('Horario', 'Horário', 235.0, cell_left_style),
        ('Data', 'Data', 54.0, cell_center_style),
    ]
    for key, label in punch_cols:
        col_defs.append((key, label, 44.0, cell_center_style))

    total_def_width = sum(c[2] for c in col_defs)
    col_widths = [(c[2] / total_def_width) * available_width for c in col_defs]

    table_data = [[Paragraph(escape(c[1]), header_cell_style) for c in col_defs]]
    for item in rows:
        table_data.append([
            Paragraph(escape(str(item.get(c[0]) or '')), c[3])
            for c in col_defs
        ])

    table = Table(table_data, colWidths=col_widths, repeatRows=1)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E3A8A')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, 0), 6),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 6),
        ('TOPPADDING', (0, 1), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 1), (-1, -1), 4),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
    ]))

    elements.append(table)
    doc.build(elements)
    buffer.seek(0)
    return buffer
