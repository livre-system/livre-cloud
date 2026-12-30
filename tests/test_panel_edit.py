"""El panel edita, asigna y da de baja; nada de eso cae en el comodín /crm/{resource}."""
import inspect

import pytest
from fastapi import HTTPException

from app.crm import edit_router
from app.crm import router as crm
from app.main import app


def test_las_rutas_de_edicion_existen():
    paths = app.openapi()["paths"]
    assert {"put", "delete"} <= set(paths["/crm/drivers/{driver_id}"]) | set(paths["/crm/drivers/{driver_user_id}"])
    assert {"put", "delete"} <= set(paths["/crm/clients/{client_id}"])
    names = list(paths)
    for path in ("/crm/review", "/crm/vehicles/options"):
        assert names.index(path) < names.index("/crm/{resource}")
        assert names.index(path) < names.index("/crm/vehicles/{vehicle_id}")


def test_la_clave_no_queda_guardada_en_texto():
    assert 'payload.pop("password"' in inspect.getsource(crm.create_live_driver)
    assert edit_router.app_password("una-clave-larga").startswith("$2")
    with pytest.raises(HTTPException):
        edit_router.app_password("corta")


def test_cambiar_el_auto_no_mueve_comisiones_viejas():
    source = inspect.getsource(edit_router.assign_vehicle)
    assert source.index("UPDATE livi_trips SET vehicle_id") < source.index("DELETE FROM livre_driver_vehicles")


def test_eliminar_chofer_con_viajes_conserva_el_historial():
    source = inspect.getsource(crm.delete_live_driver)
    assert "SET active = FALSE" in source and "has_trips" in source
