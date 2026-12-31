from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, Field, model_validator

from app.mobility.address import short_address

from app.mobility.status import TripStatus
DriverOperationalStatus = Literal["available", "unavailable", "out_of_service"]


class CancelTripRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class LocationUpdate(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    device_id: str = Field(min_length=8, max_length=100)


class TracePoint(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    # Antigüedad del punto y no la hora: el reloj del teléfono puede estar mal.
    age_ms: int = Field(ge=0, le=24 * 60 * 60 * 1000)


class TraceBatch(BaseModel):
    device_id: str = Field(min_length=8, max_length=100)
    points: list[TracePoint] = Field(min_length=1, max_length=500)


class StatusUpdate(BaseModel):
    status: TripStatus
    reason: str | None = Field(default=None, max_length=500)


class DriverOperationalStatusUpdate(BaseModel):
    status: DriverOperationalStatus


class DriverOperationalStatusResponse(BaseModel):
    status: DriverOperationalStatus


class TripQuoteRequest(BaseModel):
    origin: str = Field(min_length=3, max_length=240)
    destination: str = Field(min_length=3, max_length=240)
    # Direcciones adicionales en orden, después del destino (hasta 3 más: 4 en total).
    extra_destinations: list[str] = Field(default_factory=list, max_length=3)
    origin_latitude: float | None = None
    origin_longitude: float | None = None
    destination_latitude: float | None = None
    destination_longitude: float | None = None


class TripRequest(BaseModel):
    origin: str = Field(min_length=3, max_length=240)
    destination: str = Field(min_length=3, max_length=240)
    # Direcciones adicionales en orden, después del destino (hasta 3 más: 4 en total).
    extra_destinations: list[str] = Field(default_factory=list, max_length=3)
    passenger: str = Field(default="Pasajero de prueba", min_length=2, max_length=120)
    whatsapp_user: str = Field(default="web-test", min_length=2, max_length=120)
    # Teléfono de contacto que el pasajero deja en la app (para que el conductor pueda llamarlo).
    passenger_phone: str | None = Field(default=None, max_length=40)
    source: str | None = Field(default=None, max_length=20)
    fare: Decimal = Field(gt=0)
    service_type_id: int | None = Field(default=None, ge=1)
    activity_type: Literal["real", "test"] = "real"
    origin_latitude: float | None = None
    origin_longitude: float | None = None
    destination_latitude: float | None = None
    destination_longitude: float | None = None
    scheduled_at: datetime | None = None


class TripRequestResponse(BaseModel):
    trip_id: int
    tracking_token: str
    tracking_url: str
    status: str
    message: str
    fare: float | None = None
    currency: str = "ARS"


class PublicTrip(BaseModel):
    id: int
    origin: str
    destination: str
    origin_short: str | None = None
    destination_short: str | None = None
    status: str
    created_at: datetime | None = None
    driver_name: str | None = None

    @model_validator(mode="after")
    def _fill_short_addresses(self):
        self.origin_short = self.origin_short or short_address(self.origin)
        self.destination_short = self.destination_short or short_address(self.destination)
        return self
    plate: str | None = None
    vehicle_model: str | None = None
    vehicle_color: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    location_updated_at: datetime | None = None
    fare: float | None = None
    original_fare: float | None = None
    discount_percentage: float | None = None
    discount_amount: float | None = None
    final_fare: float | None = None
    fare_source: str | None = None
    scheduled_at: datetime | None = None


class PassengerTrackingTrip(PublicTrip):
    driver_reassignment_pending: bool = False
    cancellation_reason: str | None = None


class StreetMeter(BaseModel):
    """Contador en vivo del viaje de la calle."""
    km: float
    fare: float
    price_per_km: float
    fixed_cost: float
    latitude: float | None = None
    longitude: float | None = None
    # Antigüedad del último punto contado: la app suma lo que todavía no pudo mandar.
    age_ms: int = 0


class DriverTrip(PublicTrip):
    """Viaje asignado al conductor autenticado."""
    origin_latitude: float | None = None
    route_distance_km: float | None = None
    origin_longitude: float | None = None
    destination_latitude: float | None = None
    destination_longitude: float | None = None
    service_type_id: int | None = None
    service_type_name: str | None = None
    fare: float | None = None
    driver_fare: float | None = None
    original_fare: float | None = None
    discount_percentage: float | None = None
    discount_amount: float | None = None
    final_fare: float | None = None
    fare_source: str | None = None
    scheduled_at: datetime | None = None
    passenger_name: str | None = None
    passenger_phone: str | None = None
    requested_by_name: str | None = None
    # Viaje de la calle: sin pedido previo, se cobra por lo recorrido.
    is_street: bool = False
    meter: StreetMeter | None = None


class DriverHistoryItem(BaseModel):
    id: int
    origin: str
    destination: str
    status: str
    completed_at: datetime | None = None
    service_type_id: int | None = None
    fare: float | None = None
    driver_fare: float | None = None
    original_fare: float | None = None
    discount_percentage: float | None = None
    discount_amount: float | None = None
    final_fare: float | None = None
    fare_source: str | None = None
    passenger_name: str | None = None
    origen_latitude: float | None = None
    origen_longitude: float | None = None
    destino_latitude: float | None = None
    destino_longitude: float | None = None
    route_distance_km: float | None = None
    is_street: bool = False


class DriverHistoryResponse(BaseModel):
    total: int
    total_revenue: float | None = None
    driver_revenue: float | None = None
    commission: float | None = None
    street_trips: int = 0
    street_revenue: float = 0
    items: list[DriverHistoryItem]


class DriverShiftClosureCreate(BaseModel):
    closure_date: date


class DriverShiftClosure(BaseModel):
    # El identificador es UUID en la base original y numérico en las bases nuevas.
    id: Annotated[str, BeforeValidator(str)]
    closure_date: date
    trip_count: int
    total_revenue: float | None = None
    driver_revenue: float | None = None
    commission: float | None = None
    street_trips: int = 0
    created_at: datetime | None = None


class TripMessageCreate(BaseModel):
    body: str = Field(min_length=1, max_length=1000)
    client_message_id: str | None = Field(default=None, min_length=8, max_length=100)
    session_id: str | None = Field(default=None, min_length=8, max_length=100)


class TripMessage(BaseModel):
    id: int
    trip_id: int
    channel: str
    sender_role: str
    sender_id: str | None = None
    body: str
    created_at: datetime


class HandieOpenRequest(BaseModel):
    trip_id: int | None = None


class HandieMessageCreate(BaseModel):
    body: str = Field(default="Audio del handie", min_length=1, max_length=1000)
    audio_data: str | None = Field(default=None, max_length=3_000_000)
    audio_type: str | None = Field(default=None, max_length=80)
    client_message_id: str | None = Field(default=None, min_length=8, max_length=100)


class HandieVoiceEventCreate(BaseModel):
    role: Literal["driver", "assistant"]
    body: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = Field(default=None, max_length=120)
    event_id: str | None = Field(default=None, min_length=8, max_length=120)


class HandieReassignRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)
    confirmed: bool = False
    replace_driver: bool = False


class HandieIncidentRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)
    current_location: str = Field(min_length=3, max_length=300)
    can_continue: bool = False
    replace_driver: bool = False
    confirmed: bool = False
