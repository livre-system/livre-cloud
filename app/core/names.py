"""Primer nombre de una persona. Es el único lugar que decide cómo se la llama.

La base conserva nombre y apellido; hacia afuera (Livi, tarjetas, mensajes, mapa) se usa
solo el primer nombre. Muchos registros vienen como "PEREZ EZEQUIEL", así que tomar la
primera palabra no alcanza: se busca la que es un nombre de pila.
"""
import re
import unicodedata

GIVEN_NAMES = frozenset("""
abel abigail abril adela adelina adolfo adrian adriana agustin agustina aida ailen ainara aixa alan alba alberto aldana aldo
alejandra alejandro alejo alexander alexis alfonsina alfredo alicia alma alvaro amalia amanda ambar amelia amelie amparo ana
anabel anabella anahi analia andrea andres angel angela angeles angelica angelina anibal anita antonella antonia antonio
araceli ariadna ariana ariel armando arturo astor atilio augusto aurelio aurora ayelen azul barbara bautista beatriz belen
benicio benjamin bernarda bernardo betina bianca blanca brenda brian bruna bruno camila camilo candela candelaria carina carla
carlos carmen carola carolina catalina cecilia celeste celia celina cesar chiara cintia clara claudia claudio clemente
constanza cora cristian cristina cristobal cynthia daiana daira dalma damian daniel daniela dante dario david debora delfina
delia diana diego dina dolores domingo dora dylan edgardo edith eduardo efrain elba elena eliana elias elina elisa elizabeth
eloisa elsa elvira emanuel emilce emilia emiliano emilio emma enrique enzo eric erica erika ernestina ernesto esteban estefania
estela ester esther eugenia eugenio eusebio eva evangelina evelyn exequiel ezequiel fabian fabiana fabio fabricio facundo
fatima fausto federico felicitas felipe felisa felix fermin fernanda fernando fidel fiorella flavia flavio flor florencia
florentina francesca francesco francisca francisco franco gabriel gabriela gaspar gaston genaro georgina geraldine gerardo
german gilberto gilda gino giovanni gisela giselle giuliana gladys gloria gonzalo graciela gregorio griselda guadalupe guido
guillermina guillermo gustavo haydee hebe hector helena heriberto hernan hilda horacio hugo humberto ian ignacio ileana ines
inti irene iris irma isaac isabel isabella isidro ismael ivan ivana jacinto jacqueline javier jazmin jeremias jeronimo
jesica jessica jesus joana joaquin joaquina joel johana jonas jonatan jonathan jorge jorgelina jose josefa josefina josue
juan juana juanita judith julia julian juliana julieta julio justina karen karina karla katherine kevin laila lara laura
lautaro leandro leila leon leonardo leonel leonor leopoldo leticia lia lidia lila lilia lilian liliana lisandro liz lola lorena
lorenza lorenzo lourdes luana luca lucas lucia luciana luciano lucila lucio lucrecia luis luisa luisina luz mabel macarena
magali magdalena maia maite malena manuel manuela marcela marcelo marcia marco marcos margarita maria marian mariana marianela
mariano maribel mariel mariela marilina marina mario marisa marisol marta martha martin martina mateo matias matilda matilde
mauricio mauro maxi maximiliano maximo maya mayra melania melina melisa mercedes mia micaela michelle miguel mijael mikaela
milagros milena miranda miriam mirta moises monica morena myriam nadia nahir nahuel nancy naomi natalia natasha nazarena
nazareno nehuen nelida nelly nelson nestor nicanor nicolas nicole nilda noelia noemi nora norberto norma octavio ofelia olga
olivia omar orlando oriana oscar osvaldo pablo paloma pamela paola patricia patricio paula paulina paulo pedro pia pilar
priscila quimey rafael rafaela ramiro ramon ramona raquel raul rebeca regina reinaldo renata renzo ricardo rita roberta roberto
rocio rodolfo rodrigo rogelio romina romeo roque rosa rosalia rosana rosario roxana ruben rufino ruth sabina sabrina salvador
samanta samira samuel sandra santiago santino santos sara saul sebastian selena selva serena sergio silvana silvia silvina
silvio simon sofia sol soledad sonia stella susana tadeo tamara tania tatiana teo teodoro teresa thiago tiago tiziano tobias
tomas trinidad ulises uma uriel ursula valentin valentina valentino valeria vanesa vanina vera veronica vicente victor victoria
vilma vilma violeta virginia viviana walter wanda washington wilson ximena yamila yanina yesica yolanda zaira zoe zulema
""".split())

SURNAMES = frozenset("""
acosta acuña aguilar aguirre alarcon alonso alvarez alvarado andrade aranda arce arias avila ayala baez barrera barrios benitez
blanco bravo bustos caballero cabrera caceres campos cano cardozo carrizo castillo castro chavez contreras cordoba coronel
correa cortez cruz dominguez diaz duarte escobar espinosa farias fernandez ferreira ferreyra figueroa flores franco fuentes
galvan garcia gimenez godoy gomez gonzales gonzalez guerrero gutierrez guzman hernandez herrera ibarra iglesias jimenez juarez
ledesma lopez lucero luna maldonado mansilla marquez martinez medina mendez mendoza miranda molina montenegro montes morales
moreno moyano muñoz navarro nuñez ojeda olivera ortega ortiz pacheco paez paz peralta pereyra perez pereira ponce quiroga ramirez
ramos rey reyes rios rivas rivera rivero robledo rodriguez rojas rolon roldan romero rosales ruiz salas salazar sanchez sandoval
silva soria sosa soto suarez toledo torres valdez vargas vasquez vazquez vega velazquez vera vergara vera villalba zapata zarate
""".split())


def _plain(word: str) -> str:
    text = unicodedata.normalize("NFD", word.casefold())
    return "".join(c for c in text if unicodedata.category(c) != "Mn")


_GIVEN = frozenset(_plain(x) for x in GIVEN_NAMES)
_SURNAMES = frozenset(_plain(x) for x in SURNAMES)


def _nice(word: str) -> str:
    return word.capitalize() if word.islower() or (word.isupper() and len(word) > 1) else word


def first_name(value: str | None) -> str:
    """Primer nombre, o "" si solo se conoce un apellido ("Perez")."""
    text = str(value or "").strip()
    if "," in text:  # "Perez, Ezequiel"
        last, given = text.split(",", 1)
        text = f"{given.strip()} {last.strip()}"
        words = re.findall(r"[^\W\d_][^\s,]*", given)
        if words:
            return _nice(words[0])
    words = [w for w in text.split() if re.search(r"[^\W\d_]", w)]
    if not words:
        return ""
    if _plain(words[0]) in _GIVEN:
        return _nice(words[0])
    for word in words[1:]:
        if _plain(word) in _GIVEN:
            return _nice(word)
    for word in words:  # nombres poco comunes: el primero que no sea un apellido conocido
        if _plain(word) not in _SURNAMES:
            return _nice(word)
    return ""


def display_name(value: str | None) -> str:
    """Como first_name, pero si solo hay apellido lo muestra para no perder quién es."""
    words = str(value or "").replace(",", " ").split()
    return first_name(value) or (_nice(words[0]) if words else "")


def split_name(value: str | None) -> tuple[str, str]:
    """(nombre, apellido) para guardar en la base; no se descarta ninguna palabra."""
    words = str(value or "").replace(",", " ").split()
    given = display_name(value)
    for i, word in enumerate(words):
        if word.casefold() == given.casefold():
            return given, " ".join(words[:i] + words[i + 1:])
    return given, ""


_NO_NAME = {"", "pasajero", "pasajero web", "pasajero de prueba"}


def passenger_label(trip) -> str | None:
    """Cómo se muestra el pasajero en el panel: su nombre; si no lo dejó, el teléfono."""
    if trip.get("source") == "street":
        return "Pasajero de la calle"
    name = str(trip.get("passenger_name") or "").strip()
    if name.casefold() not in _NO_NAME and not name.lstrip("+").replace(" ", "").isdigit():
        return display_name(name)
    return trip.get("whatsapp_user") or trip.get("passenger_key") or None
