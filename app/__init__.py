from flask import Flask
from .blueprints.web.routes import web_bp
from .blueprints.api.routes import api_bp

def create_app():
    app = Flask(__name__)

    # Cargar el modelo UNA SOLA VEZ al arrancar Flask
    from .services.predictor_service import PredictorService
    app.predictor = PredictorService()

    app.register_blueprint(web_bp)
    app.register_blueprint(api_bp, url_prefix='/api/v1')
    return app
