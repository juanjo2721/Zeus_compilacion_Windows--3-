# Zeus · Race bib and chip inventory

Zeus is a Windows desktop app that tracks the bibs, timing chips and race numbers used by
**Paraguay Marathon Club**. It answers the questions that come up before every race: which
numbers are left, in which colour, and which ones are already reserved for another event.

![Zeus home screen: 10,433 numbers ready in 86 batches](docs/home.png)

*The real inventory in December 2026: 10,433 numbers ready to assign. The interface is in
Spanish, the language of the team that uses it.*

## The problem

A race needs thousands of physical numbers, grouped by colour and distance. They arrive in
boxes with number ranges, some ranges repeat between boxes, and what is left over goes back
to stock for the next event. One mistake can put two runners with the same number in the
same race.

## What it does

- **Stock by range.** Load a box as a range (for example 2001–3200, blue). Zeus tracks every
  unit in it: available, assigned, leftover, used or discarded.
- **Overlap detection.** If a new range shares numbers with a loaded one, Zeus shows exactly
  which numbers match and asks for confirmation before saving it as a separate batch.
- **Assign by quantity.** Ask for “450 blue for the 10K” and Zeus proposes the blocks. It
  uses leftovers first when a number is repeated, and never repeats a number in one event.
- **After the race.** Close an assignment with the last number used, and the rest goes back
  to stock as leftovers.
- **Corrections with a history.** Fix, split or void a batch, or cancel part of an
  assignment. Every change is recorded with its reason.
- **Exports.** Full inventory to Excel, assignments and availability to CSV.
- **Feeds Poseidon.** Export an event (name, date, distances) as the brief that Poseidon loads,
  so nobody types it twice.

| Available blocks (real inventory) | Assignments (demo data) |
|---|---|
| ![Available blocks by batch, colour and range](docs/availability.png) | ![Assignments by event and distance](docs/assignments.png) |

## Keeping the data safe

The inventory is live operational data, so the app is careful with it:

- **Verified backups.** Zeus makes a backup every time it opens and before corrections and
  clean-ups. Each copy has to pass SQLite's integrity check before it is kept.
- **Test a backup safely.** Any backup can be opened as a *test copy* in a separate folder,
  without touching the live database.
- **Preview, then check again.** Assigning by quantity shows a preview. When you confirm,
  Zeus checks that the stock hasn't changed since, inside a single database transaction.
- **No startup on error.** If the database can't be backed up or updated, the app doesn't
  open and explains why.

## Try it with demo data

You need Windows and Python 3.12 or later. Download or clone this repository, then:

```bash
pip install -r requirements.txt
python crear_base_demo.py     # creates a database with fictional events and stock
python app_pmc_v2.py
```

The demo script never replaces an existing database.

## Build the Windows app

Double-click `Compilar_Zeus.cmd`, or run `python compilar_zeus.py`. It builds `Zeus.exe` with
PyInstaller in a clean virtual environment. GitHub Actions runs the same build on every push
to `main`, and fails if a database file ends up in the package. Instructions in Spanish are
in [LEEME.txt](LEEME.txt).

## Built with

Python · CustomTkinter · SQLite · openpyxl · PyInstaller · GitHub Actions

| File | Role |
|---|---|
| `app_pmc_v2.py` | The app: interface, stock and assignment logic, backups and exports |
| `migrar_lotes_duplicados.py` | Database migration that allows repeated numbers in different batches |
| `crear_base_demo.py` | Demo database with fictional data |
| `compilar_zeus.py` | Windows build |

## Part of Cronos

Zeus belongs to **Cronos**, a set of tools for race operations. See also
[Poseidon](https://github.com/juanjo2721/poseidon), which checks event pages before they are
published.
