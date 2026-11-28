from src.sql import SqlTemplate

with open("src/sql/wrapped/base.sql") as f:
    BASE = f.read()


def _query(name):
    template = SqlTemplate(f"src/sql/wrapped/{name}.sql")
    return lambda: template(base=BASE)


totals = _query("totals")
modes = _query("modes")
records = _query("records")
calendar = _query("calendar")
time_of_day = _query("time_of_day")
streak = _query("streak")
countries = _query("countries")
stations = _query("stations")
extremes = _query("extremes")
operators = _query("operators")
routes = _query("routes")
trainset = _query("trainset")
population = _query("population")
busiest_day = _query("busiest_day")
map_lines = _query("map")
