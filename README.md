# PrecioWatt Colombia — RF Híbrido v8

Aplicación Flask integrada con el modelo **RF Híbrido v8** de predicción del precio de bolsa eléctrica en Colombia.

## Estructura esperada del proyecto

```
preciowatt_v3_flask/
├── run.py
├── requirements.txt
├── model_assets/                          ← DEBES CREAR ESTA CARPETA
│   ├── rf_hibrido_v5.pkl                  ← copia desde tu proyecto local
│   ├── config_v5.pkl                      ← copia desde tu proyecto local
│   └── dataset_diario_2023_2026_marzo.csv ← copia desde tu proyecto local
├── cache_simem/                           ← se crea automáticamente
├── app/
│   ├── __init__.py
│   ├── services/
│   │   ├── __init__.py
│   │   └── predictor_service.py
│   ├── blueprints/
│   │   ├── api/routes.py
│   │   └── web/routes.py
│   ├── templates/
│   │   ├── index.html
│   │   ├── base.html
│   │   └── clima.html
│   ├── static/
│   │   ├── css/app.css
│   │   └── js/app.js
│   └── data/
│       ├── departamentos_colombia.json
│       └── clima_mock.json
```

## Setup

```bash
# 1. Crear carpeta de assets del modelo
mkdir model_assets

# 2. Copiar tus archivos del modelo
cp /ruta/a/rf_hibrido_v5.pkl           model_assets/
cp /ruta/a/config_v5.pkl               model_assets/
cp /ruta/a/dataset_diario_2023_2026_marzo.csv  model_assets/

# 3. Instalar dependencias
python -m venv .venv
source .venv/bin/activate          # Linux/Mac
# .venv\Scripts\activate           # Windows
pip install -r requirements.txt

# 4. Arrancar Flask
python run.py
```

## Rutas

| Ruta | Descripción |
|------|-------------|
| `/` | Página principal con predictor integrado |
| `/clima` | Módulo climatológico con mapa |
| `GET /api/v1/prediccion/status` | Estado del modelo (versión, desfase, caché) |
| `GET /api/v1/prediccion/historico?dias=60` | Últimos N días reales del dataset |
| `POST /api/v1/prediccion/diaria` | **Predicción real del modelo RF v8** |
| `GET /api/v1/health` | Health check |

## Uso del endpoint de predicción

```bash
# Modo B: futuro (próximos 7 días desde la última fecha del dataset)
curl -X POST http://localhost:5000/api/v1/prediccion/diaria \
  -H "Content-Type: application/json" \
  -d '{"modo": "B", "dias": 7}'

# Modo A: histórico (últimos 14 días conocidos)
curl -X POST http://localhost:5000/api/v1/prediccion/diaria \
  -H "Content-Type: application/json" \
  -d '{"modo": "A", "dias": 14}'

# Modo C: rango personalizado
curl -X POST http://localhost:5000/api/v1/prediccion/diaria \
  -H "Content-Type: application/json" \
  -d '{"modo": "C", "fecha_inicio": "2026-03-01", "fecha_fin": "2026-03-24"}'
```

## Notas

- La primera predicción en **Modo B o C futuro** descarga ~4 datasets de SIMEM (10-30s).
- Las siguientes ejecuciones usan el **caché en `cache_simem/`** (TTL: 2 días).
- El **Modo A (histórico)** nunca descarga SIMEM — usa el dataset local directamente.
- El warning de sklearn `X does not have valid feature names` es cosmético — no afecta resultados.
