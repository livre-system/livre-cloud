from app.voice import elevenlabs_trip as trip

MAP = {"origen_latitude": -38.71, "origen_longitude": -62.26, "destino_latitude": -38.73, "destino_longitude": -62.24}


def test_un_pedido_solo_con_direcciones_se_ubica_en_el_mapa(monkeypatch):
    monkeypatch.setattr(trip, "resolve_trip_coordinates", lambda origin, destination: MAP)
    assert trip._trip_coordinates({"origen": "Alsina 65", "whatsapp_user": "549"}, "Alsina 65", "Brown 1700") == MAP


def test_respeta_las_coordenadas_que_ya_vienen(monkeypatch):
    monkeypatch.setattr(trip, "resolve_trip_coordinates", lambda *_: (_ for _ in ()).throw(AssertionError("no debe buscar")))
    given = {"origin_latitude": "-38.71", "origin_longitude": -62.26, "destination_latitude": -38.73, "destination_longitude": -62.24}
    assert trip._trip_coordinates(given, "a", "b") == MAP


def test_si_el_mapa_falla_el_viaje_se_registra_igual(monkeypatch):
    monkeypatch.setattr(trip, "resolve_trip_coordinates", lambda *_: (_ for _ in ()).throw(RuntimeError("sin mapa")))
    assert trip._trip_coordinates({}, "a", "b") == {}
