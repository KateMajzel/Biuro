#!/usr/bin/env python3
"""Częściowe dane z kolejnych maili mają się uzupełniać, nie znikać.

    python testy/test_uzupelnianie_danych.py

Osobna tymczasowa baza, syntetyczne dane i atrapy poczty/modelu. Sprawdzamy
zarówno zapis w SQLite, jak i status zgłoszenia po rzeczywistym przebiegu
pipeline'u. Nie mierzymy jakości ekstrakcji ani nie łączymy się z siecią.
"""

import io
import os
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

KORZEN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KORZEN))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import baza_testowa  # noqa: E402,F401

from biuro import baza  # noqa: E402
from biuro.config import Konfiguracja  # noqa: E402
from biuro.deterministyczne import WynikDeterministyczny  # noqa: E402
from biuro.mail import pipeline  # noqa: E402
from biuro.mail.imap_client import Mail  # noqa: E402
from biuro.schemas import DaneWrazliwe, Klasyfikacja, TypMaila, Uczestnik  # noqa: E402

POLA = ("data_urodzenia", "pesel", "numer_dokumentu", "ulica", "kod_pocztowy", "miasto")
PELNE = dict(zip(POLA, (
    "2000-01-01", "00000000000", "TEST-DOK-1", "Testowa 1", "00-000", "Testowo",
)))
TERMIN = "2027-01-31"


def zapisane(zgloszenie_id: int) -> dict:
    with baza.polaczenie() as conn:
        wiersz = conn.execute(
            "SELECT data_urodzenia, pesel, numer_dokumentu, ulica, kod_pocztowy, "
            "miasto, usunac_po FROM dane_wrazliwe WHERE zgloszenie_id = ?",
            (zgloszenie_id,),
        ).fetchone()
    return dict(wiersz) if wiersz is not None else {}


def status(zgloszenie_id: int) -> str:
    with baza.polaczenie() as conn:
        return conn.execute("SELECT status FROM zgloszenia WHERE id = ?",
                            (zgloszenie_id,)).fetchone()[0]


def zgloszenie(adres: str) -> int:
    return baza.zapisz_zgloszenie(
        Uczestnik(imie="Jan", nazwisko="Testowy", email=adres), "reczne"
    )


class AtrapaSkrzynki:
    def __init__(self, mail: Mail):
        self.mail = mail

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def moje_dawne_odpowiedzi(self, _ile):
        return []

    def nowe(self, **_):
        return [self.mail]

    def liczba_w_skrzynce(self):
        return 1

    def wstaw_draft(self, *_args, **_kwargs):
        raise AssertionError("Ten scenariusz nie powinien tworzyć draftu")


def mail_z_danymi(identyfikator: str, dane: DaneWrazliwe, wyjscie=None, **opcje):
    mail = Mail(message_id=f"<{identyfikator}@example.com>",
                od="pipeline@example.com", od_nazwa="Jan Testowy",
                temat="Dane do umowy", data="", tresc="Syntetyczna wiadomość testowa.")
    klasyfikacja = Klasyfikacja(
        typ=TypMaila.DANE_DO_UMOWY, pewnosc=1.0, uzasadnienie="atrapa",
        wymaga_odpowiedzi=False,
    )
    with (
        patch.object(pipeline, "Skrzynka", return_value=AtrapaSkrzynki(mail)),
        patch.object(pipeline, "zaklasyfikuj", return_value=klasyfikacja),
        patch.object(pipeline, "wyciagnij_dane_wrazliwe",
                     return_value=(dane, WynikDeterministyczny())),
        patch.object(pipeline, "chat_json", side_effect=AssertionError("Wywołanie modelu")),
        patch.object(pipeline, "napisz_draft", side_effect=AssertionError("Tworzenie draftu")),
        redirect_stdout(wyjscie if wyjscie is not None else io.StringIO()),
    ):
        return pipeline.przebieg(**opcje)


def przypadki(sprawdz) -> None:
    zid = zgloszenie("baza@example.com")
    wynik = baza.zapisz_dane_wrazliwe(
        zid, DaneWrazliwe(pesel=PELNE["pesel"], data_urodzenia=PELNE["data_urodzenia"]),
        usunac_po=TERMIN,
    )
    sprawdz("pierwszy zapis zachowuje dane i termin w SQLite",
            zapisane(zid) == {**dict.fromkeys(POLA), "pesel": PELNE["pesel"],
                             "data_urodzenia": PELNE["data_urodzenia"], "usunac_po": TERMIN})
    sprawdz("pierwszy zapis zwraca rzeczywiście zapisane pola",
            isinstance(wynik, DaneWrazliwe)
            and {p: getattr(wynik, p) for p in POLA} == {p: zapisane(zid)[p] for p in POLA})

    wynik = baza.zapisz_dane_wrazliwe(
        zid, DaneWrazliwe(**{p: PELNE[p] for p in POLA if p not in ("pesel", "data_urodzenia")})
    )
    oczekiwane = {**PELNE, "usunac_po": TERMIN}
    sprawdz("druga wiadomość uzupełnia rekord bez utraty wcześniejszych pól",
            zapisane(zid) == oczekiwane)
    sprawdz("zwrócony model zawiera komplet scalonych danych",
            isinstance(wynik, DaneWrazliwe) and wynik.braki_do_umowy() == []
            and {p: getattr(wynik, p) for p in POLA} == PELNE)

    for puste, opis in ((None, "None"), ("", "pusty tekst"), (" \t\n", "białe znaki")):
        baza.zapisz_dane_wrazliwe(
            zid, DaneWrazliwe(**dict.fromkeys(POLA, puste)), usunac_po=puste
        )
        sprawdz(f"puste wejście ({opis}) zachowuje wcześniejsze pola i termin",
                zapisane(zid) == oczekiwane)

    baza.zapisz_dane_wrazliwe(
        zid, DaneWrazliwe(numer_dokumentu="TEST-DOK-2", miasto="Nowe Testowo"),
        usunac_po="2027-02-28",
    )
    oczekiwane.update(numer_dokumentu="TEST-DOK-2", miasto="Nowe Testowo", usunac_po="2027-02-28")
    sprawdz("niepuste nowe wartości korygują wybrane pola i termin",
            zapisane(zid) == oczekiwane)

    przed_innym_zgloszeniem = zapisane(zid)
    pusty_id = zgloszenie("puste@example.com")
    baza.zapisz_dane_wrazliwe(pusty_id, DaneWrazliwe(**dict.fromkeys(POLA, " \t")), usunac_po=" ")
    sprawdz("puste wartości przy pierwszym zapisie pozostają NULL",
            zapisane(pusty_id) == dict.fromkeys((*POLA, "usunac_po")))
    sprawdz("zapis innego zgłoszenia nie zmienia wcześniejszego rekordu",
            zapisane(zid) == przed_innym_zgloszeniem)

    # Prawdziwy przebieg i SQLite; podmienione wyłącznie granice poczty/modelu.
    pipeline_id = zgloszenie("pipeline@example.com")
    pierwszy = mail_z_danymi("pierwszy", DaneWrazliwe(
        pesel=PELNE["pesel"], data_urodzenia=PELNE["data_urodzenia"],
    ))
    sprawdz("pipeline: pierwsza częściowa wiadomość przetworzona bez błędu",
            pierwszy.liczby["bledy"] == 0 and pierwszy.liczby["dane_do_umowy"] == 1)
    sprawdz("pipeline: niepełny rekord ma status dane_czesciowe",
            status(pipeline_id) == "dane_czesciowe")
    drugi = mail_z_danymi("drugi", DaneWrazliwe(numer_dokumentu=PELNE["numer_dokumentu"]))
    sprawdz("pipeline: druga wiadomość przetworzona bez błędu", drugi.liczby["bledy"] == 0)
    sprawdz("pipeline: uzupełniające wiadomości tworzą kompletny rekord w SQLite",
            all(zapisane(pipeline_id)[p] == PELNE[p]
                for p in ("pesel", "data_urodzenia", "numer_dokumentu")))
    sprawdz("pipeline: status uwzględnia połączone dane, nie ostatnią wiadomość",
            status(pipeline_id) == "dane_komplet")

    miniony_termin = (date.today() - timedelta(days=1)).isoformat()
    baza.zapisz_dane_wrazliwe(pipeline_id, DaneWrazliwe(), usunac_po=miniony_termin)
    diagnostyka = io.StringIO()
    korekta = mail_z_danymi(
        "korekta", DaneWrazliwe(numer_dokumentu="TEST-DOK-3"),
        wyjscie=diagnostyka, szczegoly=True,
    )
    po_korekcie = zapisane(pipeline_id)
    sprawdz("pipeline: korekta nie usuwa PESEL-u ani kompletnego statusu",
            korekta.liczby["bledy"] == 0
            and po_korekcie["numer_dokumentu"] == "TEST-DOK-3"
            and po_korekcie["pesel"] == PELNE["pesel"] and status(pipeline_id) == "dane_komplet")
    sprawdz("pipeline: częściowy mail nie usuwa już minionego terminu retencji",
            po_korekcie["usunac_po"] == miniony_termin)
    sprawdz("pipeline: szczegóły pokazują pola bez wartości identyfikatorów",
            "dane do umowy:" in diagnostyka.getvalue()
            and all(wartosc not in diagnostyka.getvalue()
                    for wartosc in (PELNE["pesel"], "TEST-DOK-3")))

    powtorka = mail_z_danymi("korekta", DaneWrazliwe(numer_dokumentu="TEST-DOK-3"), ponownie=True)
    sprawdz("pipeline: ponowne przetworzenie częściowego maila zachowuje scalony rekord",
            powtorka.liczby["bledy"] == 0 and zapisane(pipeline_id) == po_korekcie
            and status(pipeline_id) == "dane_komplet")
    with baza.polaczenie() as conn:
        ile = conn.execute("SELECT COUNT(*) FROM dane_wrazliwe WHERE zgloszenie_id = ?",
                           (pipeline_id,)).fetchone()[0]
    sprawdz("pipeline: ponowne przetworzenie nie tworzy drugiego rekordu", ile == 1)

    status_przed_sucho = status(pipeline_id)
    sucho = mail_z_danymi("na-sucho", DaneWrazliwe(numer_dokumentu="NIE-ZAPISUJ"), na_sucho=True)
    sprawdz("pipeline: tryb na sucho nie zmienia danych ani statusu",
            sucho.liczby["bledy"] == 0 and zapisane(pipeline_id) == po_korekcie
            and status(pipeline_id) == status_przed_sucho)
    sprawdz("pipeline: tryb na sucho nie oznacza wiadomości jako przetworzonej",
            not baza.czy_przetworzony("<na-sucho@example.com>"))


def main() -> int:
    bledy = 0

    def sprawdz(nazwa: str, warunek: bool) -> None:
        nonlocal bledy
        if warunek:
            print(f"OK    {nazwa}")
        else:
            bledy += 1
            print(f"BŁĄD  {nazwa}")

    with tempfile.TemporaryDirectory(prefix="biuro-uzupelnianie-") as katalog:
        konfiguracja = Konfiguracja({"poczta": {"limit_na_przebieg": 20}})
        with (
            patch.dict(os.environ, {"BIURO_BAZA": str(Path(katalog) / "testowa.sqlite")}),
            patch.object(baza, "cfg", return_value=konfiguracja),
            patch.object(pipeline, "cfg", return_value=konfiguracja),
        ):
            baza.inicjuj()
            przypadki(sprawdz)

    print(f"BŁĘDY: {bledy}" if bledy else "Wszystkie przypadki przeszły.")
    return 1 if bledy else 0


if __name__ == "__main__":
    raise SystemExit(main())
