from flask import Blueprint, render_template, request
import json
from pathlib import Path

web_bp = Blueprint('web', __name__)

DATA_PATH = Path(__file__).resolve().parents[2] / 'data' / 'departamentos_colombia.json'
DEPARTAMENTOS = json.loads(DATA_PATH.read_text(encoding='utf-8'))

@web_bp.get('/')
def index():
    return render_template(
        'index.html',
        page_title='PrecioWatt Colombia — Predicción del Precio de Bolsa Eléctrica con IA Híbrida'
    )

@web_bp.get('/clima')
def clima():
    selected_slug = request.args.get('departamento', 'antioquia')
    current = next((d for d in DEPARTAMENTOS if d['slug'] == selected_slug), DEPARTAMENTOS[0])

    kpi_impacto = {
        'Alta': {'label': 'Estrés climático', 'value': 'Alto', 'color': 'var(--red)'},
        'Media': {'label': 'Estrés climático', 'value': 'Medio', 'color': 'var(--amber)'},
        'Baja': {'label': 'Estrés climático', 'value': 'Bajo', 'color': 'var(--green)'},
    }[current['nivel_alerta']]

    return render_template(
        'clima.html',
        page_title='PrecioWatt Colombia — Clima y energía',
        departamentos=DEPARTAMENTOS,
        current=current,
        kpi_impacto=kpi_impacto
    )
