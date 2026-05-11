from django.apps import AppConfig


class FuelrouteApiConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "api"
    verbose_name = "Fuel Route API"

    # Class-level station index — loaded once at startup, shared across all requests
    stations_by_state: dict = {}

    def ready(self):
        from .fuel_data import load_stations
        FuelrouteApiConfig.stations_by_state = load_stations()
        total = sum(len(v) for v in FuelrouteApiConfig.stations_by_state.values())
        print(f"[FuelRoute] Loaded {total} fuel stations across "
              f"{len(FuelrouteApiConfig.stations_by_state)} US states.")
