from django.urls import path
from .views import RouteView, FuelPricesView, HealthView

urlpatterns = [
    path("route/", RouteView.as_view(), name="route"),
    path("fuel-prices/", FuelPricesView.as_view(), name="fuel-prices"),
    path("health/", HealthView.as_view(), name="health"),
]
