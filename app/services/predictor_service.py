"""
predictor_service.py
====================
Envuelve la lógica del modelo RF Híbrido v8 (2_all_dates__1__.py)
como un servicio reutilizable para Flask.

- Carga el modelo UNA SOLA VEZ al inicializar.
- Expone predecir(modo, dias, fecha_ini_str, fecha_fin_str) → dict
- Gestiona caché SIMEM con TTL de 2 días.
- Sin input() — todos los parámetros vienen como argumentos.
"""

import os
import json
import math
import logging
import threading
import pandas as pd
import numpy  as np
import joblib
from datetime import datetime, timedelta, date
from pathlib  import Path

from pydataxm.pydatasimem import ReadSIMEM


def _nan_safe(obj):
    """Convierte recursivamente NaN/Inf a None para serialización JSON."""
    if isinstance(obj, dict):
        return {k: _nan_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_nan_safe(v) for v in obj]
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    if isinstance(obj, (np.floating,)):
        v = float(obj)
        return None if (math.isnan(v) or math.isinf(v)) else v
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    return obj

log = logging.getLogger("predictor")

# ─── Rutas relativas al directorio del servicio ───────────────────────────────
_HERE        = Path(__file__).resolve().parent
BASE_DIR     = _HERE.parents[1]                           # raíz del proyecto Flask
DATASET_PATH = BASE_DIR / "model_assets" / "dataset_diario_2023_2026_marzo.csv"
RF_PATH      = BASE_DIR / "model_assets" / "rf_hibrido_v5.pkl"
CONFIG_PATH  = BASE_DIR / "model_assets" / "config_v5.pkl"
CACHE_DIR    = BASE_DIR / "cache_simem"
CACHE_FILE   = CACHE_DIR / "contexto_fresco.parquet"
CACHE_META   = CACHE_DIR / "cache_meta.json"

CASCADA      = ["TXF","TXR","TX8","TX7","TX6","TX5","TX4","TX3","TX2","TX1"]
VERSION_RANK = {v: i+1 for i, v in enumerate(CASCADA)}
KWH_A_MWH    = 1_000
TIPOS_VALIDOS= ["Hidraulica","Termica","Solar","Eolica","Cogenerador"]
DIAS_CTX_MAX = 60
CACHE_TTL_D  = 2   # días de validez del caché SIMEM


# =============================================================================
# FEATURES
# =============================================================================

def recalcular_features(df: pd.DataFrame, feats: list) -> pd.DataFrame:
    d = df.copy()
    fs = set(feats)

    if all(c in d.columns for c in TIPOS_VALIDOS):
        d["GenTotal"] = d[TIPOS_VALIDOS].sum(axis=1).clip(lower=1.0)
        if "share_hidraulica"         in fs: d["share_hidraulica"]         = d["Hidraulica"] / d["GenTotal"]
        if "share_termica"            in fs: d["share_termica"]            = d["Termica"]    / d["GenTotal"]
        if "ratio_termica_hidraulica" in fs: d["ratio_termica_hidraulica"] = d["Termica"]    / d["Hidraulica"].clip(lower=1.0)

    pm = d["Precio_mean"]
    if "precio_media_7d"   in fs: d["precio_media_7d"]   = pm.rolling(7,  min_periods=1).mean()
    if "precio_std_14d"    in fs: d["precio_std_14d"]    = pm.rolling(14, min_periods=2).std()
    if "precio_lag_1d"     in d.columns: d["precio_lag_1d"]     = pm.shift(1)
    if "precio_lag_1d_log" in d.columns: d["precio_lag_1d_log"] = np.log1p(d["precio_lag_1d"].clip(lower=0))
    if "precio_lag_2d"     in fs: d["precio_lag_2d"]    = pm.shift(2)
    if "precio_lag_3d"     in fs: d["precio_lag_3d"]    = pm.shift(3)

    if "precio_cambio_3d"  in fs: d["precio_cambio_3d"]  = ((pm - pm.shift(3)) / pm.shift(3).clip(lower=1.0)) * 100
    if "precio_cambio_7d"  in fs: d["precio_cambio_7d"]  = ((pm - pm.shift(7)) / pm.shift(7).clip(lower=1.0)) * 100
    if "embalse_cambio_7d" in fs:
        d["embalse_cambio_7d"] = d["embalse_pct_nacional"].diff(7) if "embalse_pct_nacional" in d.columns else 0.0
    if "hidraulica_cambio_7d" in fs and "Hidraulica" in d.columns:
        hm = d["Hidraulica"].rolling(7, min_periods=1).mean()
        d["hidraulica_cambio_7d"] = hm - hm.shift(7)
    elif "hidraulica_cambio_7d" in fs: d["hidraulica_cambio_7d"] = 0.0
    if "ratio_cambio_termica" in fs and "Termica" in d.columns:
        tm = d["Termica"].rolling(7, min_periods=1).mean()
        d["ratio_cambio_termica"] = ((tm - tm.shift(7)) / tm.shift(7).clip(lower=1.0)) * 100
    elif "ratio_cambio_termica" in fs: d["ratio_cambio_termica"] = 0.0

    if "precio_sobre_media_30d" in fs:
        m30 = pm.rolling(30, min_periods=7).mean().clip(lower=1.0)
        d["precio_sobre_media_30d"] = (pm / m30) - 1
    if "ratio_termica_cambio_3d" in fs and "ratio_termica_hidraulica" in d.columns:
        d["ratio_termica_cambio_3d"] = d["ratio_termica_hidraulica"] - d["ratio_termica_hidraulica"].shift(3)
    elif "ratio_termica_cambio_3d" in fs: d["ratio_termica_cambio_3d"] = 0.0

    # dias_bajando_consecutivos — vectorizado
    if "dias_bajando_consecutivos" in fs:
        if "precio_sobre_media_30d" in d.columns:
            bajando = (d["precio_sobre_media_30d"].diff() < 0).astype(int)
            grp     = (bajando != bajando.shift()).cumsum()
            d["dias_bajando_consecutivos"] = bajando.groupby(grp).cumsum() * bajando
        else:
            d["dias_bajando_consecutivos"] = 0

    if "termica_media_7d"    in fs and "Termica"    in d.columns: d["termica_media_7d"]    = d["Termica"].rolling(7,    min_periods=1).mean()
    if "hidraulica_media_7d" in fs and "Hidraulica" in d.columns: d["hidraulica_media_7d"] = d["Hidraulica"].rolling(7, min_periods=1).mean()
    if "presion_termica_14d" in fs and "termica_media_7d" in d.columns:
        d["presion_termica_14d"] = d["termica_media_7d"] / d["hidraulica_media_7d"].clip(lower=1.0)
    if "demanda_lag_7d"      in fs and "Demanda_dia" in d.columns: d["demanda_lag_7d"]     = d["Demanda_dia"].shift(7)
    if "deficit_hidraulico"  in fs and "hidraulica_media_7d" in d.columns:
        gen_7d = d["GenTotal"].rolling(7, min_periods=1).mean().clip(lower=1.0) if "GenTotal" in d.columns else d["hidraulica_media_7d"]
        d["deficit_hidraulico"] = (d["hidraulica_media_7d"] / gen_7d) - d["share_hidraulica"]
    if "embalse_tendencia_7d" in fs and "embalse_pct_nacional" in d.columns:
        d["embalse_tendencia_7d"] = d["embalse_pct_nacional"] - d["embalse_pct_nacional"].rolling(7, min_periods=1).mean()
    if "es_fin_semana" in fs and "fecha" in d.columns:
        d["es_fin_semana"] = (pd.to_datetime(d["fecha"]).dt.dayofweek >= 5).astype("int8")

    return d


# =============================================================================
# DESCARGA SIMEM
# =============================================================================

def _descargar_rango(inicio_str: str, fin_str: str) -> pd.DataFrame:
    log.info(f"Descargando SIMEM {inicio_str} → {fin_str}")

    raw_p = ReadSIMEM("EC6945", inicio_str, fin_str).main(filter=False)
    raw_p = raw_p[raw_p["CodigoVariable"] == "PB_Nal"].copy()
    raw_p["Date"]  = pd.to_datetime(raw_p["FechaHora"]).dt.floor("h")
    raw_p["Valor"] = pd.to_numeric(raw_p["Valor"], errors="coerce")
    raw_p = raw_p[raw_p["Version"].isin(CASCADA)].copy()
    raw_p["vrank"] = raw_p["Version"].map(VERSION_RANK).astype("int8")
    raw_p = raw_p.sort_values(["Date","vrank"]).drop_duplicates("Date", keep="first")
    raw_p["fecha"] = pd.to_datetime(raw_p["Date"].dt.date)
    precio = raw_p.groupby("fecha")["Valor"].mean().reset_index().rename(columns={"Valor":"Precio_mean"})

    raw_d = ReadSIMEM("d55202", inicio_str, fin_str).main(filter=False)
    raw_d["Date"]  = pd.to_datetime(raw_d["FechaHora"]).dt.floor("h")
    raw_d["Valor"] = pd.to_numeric(raw_d["Valor"], errors="coerce")
    raw_d = raw_d[raw_d["Version"].isin(CASCADA)].copy()
    raw_d["vrank"] = raw_d["Version"].map(VERSION_RANK).astype("int8")
    raw_d = raw_d.sort_values(["Date","vrank"]).drop_duplicates(["Date","CodigoSICAgente","TipoMercado"], keep="first")
    raw_d["fecha"] = pd.to_datetime(raw_d["Date"].dt.date)
    demanda = (raw_d.groupby("fecha")["Valor"].sum().reset_index()
               .assign(Demanda_dia=lambda x: x["Valor"] / KWH_A_MWH)[["fecha","Demanda_dia"]])

    cat_raw  = ReadSIMEM("E17D25", inicio_str, fin_str).main(filter=False)
    catalogo = (cat_raw[["CodigoPlanta","TipoGeneracion"]]
                .pipe(lambda d: d[d["TipoGeneracion"].isin(TIPOS_VALIDOS)])
                .drop_duplicates("CodigoPlanta").reset_index(drop=True))
    raw_g = ReadSIMEM("8E7F3C", inicio_str, fin_str).main(filter=False)
    raw_g["Date"]  = pd.to_datetime(raw_g["FechaHora"]).dt.floor("h")
    raw_g["Valor"] = pd.to_numeric(raw_g["Valor"], errors="coerce")
    raw_g = raw_g[raw_g["CodigoVariable"] == "GIdealNal"].copy()
    raw_g = raw_g.merge(catalogo, on="CodigoPlanta", how="left").dropna(subset=["TipoGeneracion"])
    raw_g = raw_g[raw_g["TipoGeneracion"].isin(TIPOS_VALIDOS)].copy()
    raw_g = raw_g[raw_g["Version"].isin(CASCADA)].copy()
    raw_g["vrank"] = raw_g["Version"].map(VERSION_RANK).astype("int8")
    raw_g = raw_g.sort_values(["Date","CodigoPlanta","vrank"]).drop_duplicates(["Date","CodigoPlanta"], keep="first")
    raw_g["Valor_MWh"] = raw_g["Valor"] / KWH_A_MWH
    raw_g["fecha"]     = pd.to_datetime(raw_g["Date"].dt.date)
    gen = (raw_g.groupby(["fecha","TipoGeneracion"])["Valor_MWh"].sum().reset_index()
           .pivot_table(index="fecha", columns="TipoGeneracion", values="Valor_MWh",
                        aggfunc="sum", fill_value=0, observed=True).reset_index())
    gen.columns.name = None
    for t in TIPOS_VALIDOS:
        if t not in gen.columns: gen[t] = 0.0
    gen["fecha"] = pd.to_datetime(gen["fecha"])

    df = precio.merge(demanda, on="fecha", how="left").merge(gen, on="fecha", how="left")
    return df.sort_values("fecha").reset_index(drop=True)


# =============================================================================
# SERVICIO PRINCIPAL
# =============================================================================

class PredictorService:
    """Singleton-compatible: carga modelo una vez, thread-safe para predicciones."""

    def __init__(self):
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self._lock    = threading.Lock()
        self.listo    = False
        self.error_carga = None

        # Carga dataset + modelo
        try:
            self.df_hist = pd.read_csv(DATASET_PATH)
            self.df_hist["fecha"] = pd.to_datetime(self.df_hist["fecha"])
            self.df_hist = self.df_hist.sort_values("fecha").reset_index(drop=True)
            if "precio_lag_1d_log" not in self.df_hist.columns:
                self.df_hist["precio_lag_1d_log"] = np.log1p(self.df_hist["precio_lag_1d"].clip(lower=0))

            self.rf           = joblib.load(RF_PATH)
            cfg               = joblib.load(CONFIG_PATH)
            self.feats        = cfg["features"]
            self.feats_set    = set(self.feats)
            self.umbrales     = cfg["umbrales"]
            self.config       = cfg
            self.ultima_hist  = self.df_hist["fecha"].max().date()
            self.listo        = True
            log.info(f"Modelo cargado: {len(self.feats)} features | dataset hasta {self.ultima_hist}")
        except Exception as e:
            self.error_carga = str(e)
            log.error(f"Error cargando modelo: {e}")

    # ── caché SIMEM ──────────────────────────────────────────────────────────

    def _cache_valido(self) -> bool:
        if not (CACHE_FILE.exists() and CACHE_META.exists()):
            return False
        try:
            meta  = json.loads(CACHE_META.read_text())
            hasta = datetime.strptime(meta["hasta"], "%Y-%m-%d").date()
            return (date.today() - hasta).days <= CACHE_TTL_D
        except Exception:
            return False

    def _guardar_cache(self, df: pd.DataFrame):
        df.to_parquet(CACHE_FILE, index=False)
        CACHE_META.write_text(json.dumps({
            "hasta": str(df["fecha"].max().date()),
            "dias":  len(df),
            "ts":    datetime.now().isoformat(),
        }))

    # ── preparar contexto (igual que el script original) ─────────────────────

    def _preparar_contexto(self, fecha_ini_pred: date, usar_hist_directo: bool,
                           fecha_fin_pred: date) -> pd.DataFrame:
        desfase = (fecha_ini_pred - self.ultima_hist).days
        ctx_ini = fecha_ini_pred - timedelta(days=DIAS_CTX_MAX)

        if usar_hist_directo:
            df_ext = self.df_hist[self.df_hist["fecha"] >= pd.Timestamp(ctx_ini)].copy()
            return df_ext.sort_values("fecha").reset_index(drop=True)

        # OOS / Futuro
        if self._cache_valido():
            df_fresco = pd.read_parquet(CACHE_FILE)
            df_fresco["fecha"] = pd.to_datetime(df_fresco["fecha"])
            log.info(f"Cache SIMEM válido: {len(df_fresco)} días")
        else:
            if 0 < desfase < 45:
                inicio_dl = (self.ultima_hist + timedelta(days=1)).strftime("%Y-%m-%d")
                fin_dl    = (fecha_fin_pred   + timedelta(days=2)).strftime("%Y-%m-%d")
                df_nuevo  = _descargar_rango(inicio_dl, fin_dl)
                cols_hist = (["fecha","Precio_mean","Demanda_dia"] + TIPOS_VALIDOS +
                             (["embalse_pct_nacional"] if "embalse_pct_nacional" in self.df_hist.columns else []))
                df_fresco = pd.concat([
                    self.df_hist[self.df_hist["fecha"] >= pd.Timestamp(ctx_ini)][cols_hist],
                    df_nuevo
                ], ignore_index=True).drop_duplicates("fecha", keep="last")
            else:
                inicio_dl = ctx_ini.strftime("%Y-%m-%d")
                fin_dl    = (fecha_fin_pred + timedelta(days=2)).strftime("%Y-%m-%d")
                df_fresco = _descargar_rango(inicio_dl, fin_dl)
                if "embalse_pct_nacional" in self.df_hist.columns and "embalse_pct_nacional" not in df_fresco.columns:
                    emb       = self.df_hist[["fecha","embalse_pct_nacional"]].copy()
                    df_fresco = df_fresco.merge(emb, on="fecha", how="left")
                    df_fresco["embalse_pct_nacional"] = df_fresco["embalse_pct_nacional"].ffill().bfill()

            df_fresco = df_fresco.sort_values("fecha").reset_index(drop=True)
            df_fresco["precio_lag_1d"]     = df_fresco["Precio_mean"].shift(1)
            df_fresco["precio_lag_1d_log"] = np.log1p(df_fresco["precio_lag_1d"].clip(lower=0))
            self._guardar_cache(df_fresco)
            log.info(f"Cache SIMEM actualizado: {len(df_fresco)} días")

        return df_fresco.copy()

    # ── predicción día a día ─────────────────────────────────────────────────

    def _predecir_loop(self, df_ext: pd.DataFrame, fecha_ini_pred: date,
                       dias: int) -> pd.DataFrame:
        sysdate    = date.today()
        precio_map = (df_ext[df_ext["Precio_mean"].notna()]
                      .set_index("fecha")["Precio_mean"].to_dict())

        predicciones = []
        df_pred_ctx  = df_ext[df_ext["fecha"] < pd.Timestamp(fecha_ini_pred)].copy()

        for i in range(dias):
            fecha_pred = fecha_ini_pred + timedelta(days=i)
            anio_pred  = fecha_pred.year
            ts_pred    = pd.Timestamp(fecha_pred)

            df_pred_ctx = recalcular_features(df_pred_ctx, self.feats)
            fila = df_pred_ctx.tail(1).copy()

            y_naive = (float(fila["precio_lag_1d"].values[0])
                       if "precio_lag_1d" in fila.columns and not pd.isna(fila["precio_lag_1d"].values[0])
                       else float(df_pred_ctx["Precio_mean"].iloc[-1]))
            lag_log = float(np.log1p(max(y_naive, 0.01)))
            std_14d = (float(fila["precio_std_14d"].values[0])
                       if "precio_std_14d" in fila.columns and not pd.isna(fila["precio_std_14d"].values[0])
                       else float("nan"))
            dias_b  = (int(fila["dias_bajando_consecutivos"].values[0])
                       if "dias_bajando_consecutivos" in fila.columns and
                          not pd.isna(fila["dias_bajando_consecutivos"].values[0]) else 0)

            falt = [f for f in self.feats if f not in fila.columns or pd.isna(fila[f].values[0])]

            if falt:
                y_rf, y_final, decision = float("nan"), y_naive, "naive_forzado"
            else:
                X_pred       = fila[self.feats].values.astype(np.float64)
                residuo_pred = float(self.rf.predict(X_pred)[0])
                y_rf         = float(np.expm1(lag_log + residuo_pred))
                umbral       = self.umbrales.get(anio_pred,
                               self.umbrales.get(max(self.umbrales.keys()), 50.0))
                if np.isnan(std_14d) or std_14d < umbral:
                    y_final, decision = y_naive, "naive"
                else:
                    y_final, decision = y_rf, "rf"

            precio_real_val = precio_map.get(ts_pred, float("nan"))

            predicciones.append({
                "Fecha"        : str(fecha_pred),
                "Precio_Pred"  : round(y_final, 2),
                "Precio_RF"    : round(y_rf, 2) if not np.isnan(y_rf) else None,
                "Precio_Naive" : round(y_naive, 2),
                "Decision"     : decision,
                "std_14d"      : round(std_14d, 2) if not np.isnan(std_14d) else None,
                "Umbral"       : float(self.umbrales.get(anio_pred, float("nan"))),
                "dias_bajando" : dias_b,
                "Precio_Real"  : round(precio_real_val, 2) if not np.isnan(precio_real_val) else None,
                "es_futuro"    : fecha_pred > self.ultima_hist,
            })

            # Actualizar contexto
            nueva = fila.copy()
            nueva["fecha"]             = ts_pred
            nueva["Precio_mean"]       = precio_real_val if not np.isnan(precio_real_val) else y_final
            nueva["precio_lag_1d"]     = y_naive
            nueva["precio_lag_1d_log"] = np.log1p(max(y_naive, 0.01))
            for col in TIPOS_VALIDOS + ["Demanda_dia","embalse_pct_nacional"]:
                if col in df_pred_ctx.columns:
                    fila_real_ext = df_ext[df_ext["fecha"] == ts_pred]
                    if (len(fila_real_ext) > 0 and col in fila_real_ext.columns
                            and not pd.isna(fila_real_ext[col].values[0])):
                        nueva[col] = fila_real_ext[col].values[0]
                    else:
                        nueva[col] = df_pred_ctx[col].iloc[-1]
            nueva["es_fin_semana"] = int(pd.Timestamp(fecha_pred).weekday() >= 5)
            df_pred_ctx = pd.concat([df_pred_ctx, nueva], ignore_index=True)

        return pd.DataFrame(predicciones)

    # ── API pública ──────────────────────────────────────────────────────────

    def predecir(self, modo: str = "B", dias: int = 7,
                 fecha_ini_str: str = None, fecha_fin_str: str = None) -> dict:
        """
        modo: 'A' = pasado histórico, 'B' = futuro OOS, 'C' = rango libre
        dias: horizonte en días (usado en modo A y B)
        fecha_ini_str / fecha_fin_str: solo para modo C (YYYY-MM-DD)
        """
        if not self.listo:
            return {"ok": False, "error": self.error_carga or "Modelo no disponible"}

        with self._lock:
            try:
                sysdate = date.today()
                ult     = self.ultima_hist

                if modo == "A":
                    dias           = max(1, min(dias, 90))
                    fecha_fin_pred = ult
                    fecha_ini_pred = ult - timedelta(days=dias - 1)
                    usar_hist      = True
                    es_futuro      = False

                elif modo == "B":
                    dias           = max(1, min(dias, 60))
                    fecha_ini_pred = ult + timedelta(days=1)
                    fecha_fin_pred = ult + timedelta(days=dias)
                    usar_hist      = False
                    es_futuro      = True

                elif modo == "C":
                    if not fecha_ini_str or not fecha_fin_str:
                        return {"ok": False, "error": "Modo C requiere fecha_inicio y fecha_fin"}
                    fecha_ini_pred = datetime.strptime(fecha_ini_str, "%Y-%m-%d").date()
                    fecha_fin_pred = datetime.strptime(fecha_fin_str, "%Y-%m-%d").date()
                    dias           = (fecha_fin_pred - fecha_ini_pred).days + 1
                    usar_hist      = fecha_fin_pred <= ult
                    es_futuro      = fecha_fin_pred > ult
                else:
                    return {"ok": False, "error": f"Modo desconocido: {modo}"}

                df_ext    = self._preparar_contexto(fecha_ini_pred, usar_hist, fecha_fin_pred)
                df_ext    = recalcular_features(df_ext, self.feats)
                df_pred   = self._predecir_loop(df_ext, fecha_ini_pred, dias)

                # Intentar reales frescos para fechas OOS ya pasadas
                if es_futuro:
                    fechas_pasadas = [r["Fecha"] for _, r in df_pred.iterrows()
                                      if r["Precio_Real"] is None
                                      and datetime.strptime(r["Fecha"], "%Y-%m-%d").date() < sysdate]
                    if fechas_pasadas:
                        try:
                            ini_r  = min(fechas_pasadas)
                            fin_r  = max(fechas_pasadas)
                            raw_r  = ReadSIMEM("EC6945", ini_r, fin_r).main(filter=False)
                            raw_r  = raw_r[raw_r["CodigoVariable"] == "PB_Nal"].copy()
                            raw_r["Date"]  = pd.to_datetime(raw_r["FechaHora"]).dt.floor("h")
                            raw_r["Valor"] = pd.to_numeric(raw_r["Valor"], errors="coerce")
                            raw_r  = raw_r[raw_r["Version"].isin(CASCADA)].copy()
                            raw_r["vrank"] = raw_r["Version"].map(VERSION_RANK).astype("int8")
                            raw_r  = raw_r.sort_values(["Date","vrank"]).drop_duplicates("Date", keep="first")
                            raw_r["fecha"] = raw_r["Date"].dt.date.astype(str)
                            reales = raw_r.groupby("fecha")["Valor"].mean().to_dict()
                            for row in df_pred.itertuples():
                                if row.Precio_Real is None and row.Fecha in reales:
                                    df_pred.at[row.Index, "Precio_Real"] = round(reales[row.Fecha], 2)
                        except Exception as e:
                            log.warning(f"No se pudieron obtener reales: {e}")

                # Métricas
                metricas = None
                mask = df_pred["Precio_Real"].notna()
                if mask.sum() > 0:
                    from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
                    def mape(r, p):
                        r, p = np.asarray(r, float), np.asarray(p, float)
                        m = (r > 0) & ~np.isnan(p)
                        return float(np.mean(np.abs((r[m]-p[m])/r[m]))*100)
                    y_r = df_pred.loc[mask,"Precio_Real"].values.astype(float)
                    y_p = df_pred.loc[mask,"Precio_Pred"].values.astype(float)
                    y_n = df_pred.loc[mask,"Precio_Naive"].values.astype(float)
                    metricas = {
                        "hibrido": {
                            "mape": round(mape(y_r, y_p), 2),
                            "mae":  round(float(mean_absolute_error(y_r, y_p)), 2),
                            "rmse": round(float(np.sqrt(mean_squared_error(y_r, y_p))), 2),
                            "r2":   round(float(r2_score(y_r, y_p)), 4) if len(y_r) > 1 else None,
                        },
                        "naive": {
                            "mape": round(mape(y_r, y_n), 2),
                            "mae":  round(float(mean_absolute_error(y_r, y_n)), 2),
                            "rmse": round(float(np.sqrt(mean_squared_error(y_r, y_n))), 2),
                            "r2":   round(float(r2_score(y_r, y_n)), 4) if len(y_r) > 1 else None,
                        },
                        "dias_con_real": int(mask.sum()),
                    }

                n_rf    = int((df_pred["Decision"] == "rf").sum())
                n_naive = int((df_pred["Decision"] != "rf").sum())

                return _nan_safe({
                    "ok":            True,
                    "modo":          modo,
                    "fecha_inicio":  str(fecha_ini_pred),
                    "fecha_fin":     str(fecha_fin_pred),
                    "dias":          dias,
                    "es_futuro":     es_futuro,
                    "ultima_hist":   str(ult),
                    "n_rf":          n_rf,
                    "n_naive":       n_naive,
                    "predicciones":  df_pred.to_dict(orient="records"),
                    "metricas":      metricas,
                    "ref_mape_hib":  self.config.get("mape_hib", 9.32),
                    "ref_mape_naive":self.config.get("mape_naive", 13.74),
                })
            except Exception as e:
                log.exception("Error en prediccion")
                return {"ok": False, "error": str(e)}

    def status(self) -> dict:
        if not self.listo:
            return {"listo": False, "error": self.error_carga}
        cache_ok = self._cache_valido()
        meta = {}
        if CACHE_META.exists():
            try: meta = json.loads(CACHE_META.read_text())
            except Exception: pass
        return {
            "listo":         True,
            "version":       self.config.get("version","v8"),
            "features":      len(self.feats),
            "ultima_hist":   str(self.ultima_hist),
            "desfase_dias":  (date.today() - self.ultima_hist).days,
            "umbrales":      {str(k): round(float(v),2) for k,v in self.umbrales.items()},
            "cache_simem":   cache_ok,
            "cache_hasta":   meta.get("hasta"),
            "mape_ref":      self.config.get("mape_hib", 9.32),
        }

    def historico(self, dias: int = 60) -> list:
        """Últimos N días del dataset para el gráfico de contexto."""
        if not self.listo:
            return []
        tail = self.df_hist.tail(dias)[["fecha","Precio_mean","embalse_pct_nacional",
                                         "Hidraulica","Termica","Demanda_dia"]].copy()
        tail["fecha"] = tail["fecha"].dt.strftime("%Y-%m-%d")
        return tail.fillna(0).round(2).to_dict(orient="records")