from app.demo import simulator


class Cursor:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def execute(self, sql, params=()):
        self.sql.append(" ".join(sql.split()))

    def fetchall(self):
        return self.rows


def test_el_simulador_no_crea_viajes():
    import inspect
    assert "INSERT INTO livi_trips" not in inspect.getsource(simulator)


def test_retira_solo_los_inventados_y_respeta_los_de_choferes_humanos():
    cur = Cursor([{"id": 1}, {"id": 2}])
    assert simulator._remove_invented(cur) == 2
    assert "LIKE 'demo-live-%%'" in cur.sql[0] and "assigned_driver_user_id LIKE 'demo-sim-%%'" in cur.sql[0]
    assert "livre_trip_location_history" in cur.sql[1]
