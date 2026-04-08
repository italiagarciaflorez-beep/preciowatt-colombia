from flask import Blueprint, jsonify, request, current_app

api_bp = Blueprint('api', __name__)


# ─── Health / Meta ────────────────────────────────────────────────────────────

@api_bp.get('/health')
def health():
    return jsonify({"status": "ok"})


@api_bp.get('/meta')
def meta():
    return jsonify({
        "app":     "PrecioWatt Colombia",
        "modelo":  "RF Híbrido v8",
        "dataset": "SIMEM / XM — jul 2023 → mar 2026",
        "features": 22,
    })


# ─── Predictor status ─────────────────────────────────────────────────────────

@api_bp.get('/prediccion/status')
def prediccion_status():
    """Estado del modelo: listo, versión, desfase, caché SIMEM."""
    return jsonify(current_app.predictor.status())


# ─── Histórico (últimos N días reales para gráfico) ──────────────────────────

@api_bp.get('/prediccion/historico')
def prediccion_historico():
    dias = int(request.args.get('dias', 60))
    dias = max(7, min(dias, 365))
    return jsonify(current_app.predictor.historico(dias))


# ─── Predicción principal ─────────────────────────────────────────────────────

@api_bp.post('/prediccion/diaria')
def prediccion_diaria():
    """
    Body JSON (todos opcionales):
      { "modo": "B", "dias": 14 }
      { "modo": "A", "dias": 7  }
      { "modo": "C", "fecha_inicio": "2026-03-01", "fecha_fin": "2026-03-24" }

    Devuelve:
      { ok, modo, fecha_inicio, fecha_fin, dias, predicciones:[...], metricas:{...}, ... }
    """
    body         = request.get_json(silent=True) or {}
    modo         = str(body.get("modo", "B")).upper()
    dias         = int(body.get("dias", 7))
    fecha_inicio = body.get("fecha_inicio")
    fecha_fin    = body.get("fecha_fin")

    resultado = current_app.predictor.predecir(
        modo=modo,
        dias=dias,
        fecha_ini_str=fecha_inicio,
        fecha_fin_str=fecha_fin,
    )
    status_code = 200 if resultado.get("ok") else 500
    return jsonify(resultado), status_code


# ─── Clima resumen ───────────────────────────────────────────────────────────

@api_bp.get('/clima/resumen')
def clima_resumen():
    return jsonify({
        "pais":                    "Colombia",
        "dependencia_hidrica_aprox": 65,
        "mensaje": "La variación de lluvia, sequía y temperatura modifica la lectura energética del sistema y la presión percibida sobre precios y tarifas finales.",
        "nota":    "El precio de bolsa se entiende a nivel nacional; las tarifas finales pueden variar por comercializador, operador de red y mercado.",
    })
