import os
import sqlite3
import csv
import io
from urllib.parse import quote
from datetime import date, datetime
from flask import (
    Flask, render_template, request, redirect, url_for, flash, g, Response
)

# ---------------------------------------
# Config
# ---------------------------------------
APP_DB = os.environ.get("APP_DB", "app.db")

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret")
# Aluguel diário exibido no dashboard (defina RENT_PER_DAY no ambiente se quiser)
app.config["RENT_PER_DAY"] = float(os.environ.get("RENT_PER_DAY", "80"))

# ---------------------------------------
# DB helpers
# ---------------------------------------
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(APP_DB)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()

def init_db():
    db = get_db()
    db.executescript(
        """
        PRAGMA foreign_keys=ON;

        CREATE TABLE IF NOT EXISTS players (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE
        );

        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL -- YYYY-MM-DD
        );

        CREATE TABLE IF NOT EXISTS session_players (
            session_id INTEGER NOT NULL,
            player_id INTEGER NOT NULL,
            PRIMARY KEY (session_id, player_id),
            FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE,
            FOREIGN KEY (player_id) REFERENCES players(id) ON DELETE CASCADE
        );
        """
    )
    db.commit()

# ---------------------------------------
# Utils
# ---------------------------------------
def now():
    return datetime.now()

app.jinja_env.globals["now"] = now  # usado no template

def get_period_from_args():
    """
    Aceita:
    - month=YYYY-MM  -> (YYYY, MM)
    - year=YYYY      -> (YYYY, None)  # ano inteiro
    - vazio          -> mês atual
    """
    m = (request.args.get("month") or "").strip()
    y = request.args.get("year", type=int)

    if m:
        try:
            y2, m2 = m.split("-", 1)
            return int(y2), int(m2)
        except Exception:
            pass

    if y:
        return y, None

    t = date.today()
    return t.year, t.month

def _period_clause(alias, year, month):
    """Retorna (sql, params) para filtrar por período usando a coluna alias.date."""
    if month:
        return f"strftime('%Y-%m', {alias}.date)=?", (f"{year:04d}-{month:02d}",)
    else:
        return f"strftime('%Y', {alias}.date)=?", (f"{year:04d}",)

def list_players(db):
    rows = db.execute("SELECT id, name FROM players ORDER BY name ASC").fetchall()
    return [(r["id"], r["name"]) for r in rows]

def list_sessions(db, year, month):
    """Retorna lista de sessões + nomes dos presentes (para listar no dashboard/sessões)."""
    where_sql, where_params = _period_clause("sessions", year, month)
    sess = db.execute(
        f"SELECT id, date FROM sessions WHERE {where_sql} ORDER BY date DESC",
        where_params,
    ).fetchall()
    month_str = f"{year:04d}-{month:02d}" if month else ""

    result = []
    for s in sess:
        attendees = db.execute(
            """
            SELECT p.id, p.name
            FROM session_players sp
            JOIN players p ON p.id = sp.player_id
            WHERE sp.session_id = ?
            ORDER BY p.name ASC
            """,
            (s["id"],),
        ).fetchall()
        result.append((s["id"], s["date"], [(a["id"], a["name"]) for a in attendees]))
    return result, month_str

def _month_pt_br(m):
    nomes = ["Jan","Fev","Mar","Abr","Mai","Jun","Jul","Ago","Set","Out","Nov","Dez"]
    return nomes[m-1] if isinstance(m, int) and 1 <= m <= 12 else ""

# Preenche automaticamente year quando não vier nos links de export/whatsapp
@app.url_defaults
def add_defaults(endpoint, values):
    if endpoint in ("export_csv", "whatsapp"):
        if "year" not in values or not values["year"]:
            y, _m = get_period_from_args()
            values.setdefault("year", y)

# ---------------------------------------
# Rotas
# ---------------------------------------
@app.before_request
def _ensure_db():
    init_db()

@app.route("/")
def index():
    year, month = get_period_from_args()
    db = get_db()

    # --- métricas do período ---
    where_sql_s, where_params_s = _period_clause("sessions", year, month)
    total_sessoes = db.execute(
        f"SELECT COUNT(*) c FROM sessions WHERE {where_sql_s}",
        where_params_s,
    ).fetchone()["c"]

    where_sql_sp, where_params_sp = _period_clause("s", year, month)
    total_presencas = db.execute(
        f"""
        SELECT COUNT(*) c
        FROM session_players sp
        JOIN sessions s ON s.id = sp.session_id
        WHERE {where_sql_sp}
        """,
        where_params_sp,
    ).fetchone()["c"]

    rent_per_day = float(app.config["RENT_PER_DAY"])
    total_amount = float(total_sessoes) * rent_per_day

    # --- lista de sessões do período (mês OU ano inteiro) ---
    period_sessions, month_str = list_sessions(db, year, month)

    # --- POR JOGADOR (dias e valor rateado por presença) ---
    rows = db.execute(
        f"""
        WITH cnt AS (
          SELECT sp2.session_id AS sid, COUNT(*) AS cnt
          FROM session_players sp2
          GROUP BY sp2.session_id
        )
        SELECT p.id   AS id,
               p.name AS name,
               COUNT(*) AS days,
               SUM(? / cnt.cnt) AS value
        FROM session_players sp
        JOIN sessions s ON s.id = sp.session_id
        JOIN players  p ON p.id = sp.player_id
        JOIN cnt      ON cnt.sid = sp.session_id
        WHERE {where_sql_sp}
        GROUP BY p.id, p.name
        ORDER BY value DESC, p.name ASC
        """,
        (rent_per_day, *where_params_sp),
    ).fetchall()

    players_totals = [
        {"id": r["id"], "name": r["name"], "days": int(r["days"]), "value": float(r["value"] or 0.0)}
        for r in rows
    ]

    report = {
        "year": year,
        "month": month,
        "total_sessoes": int(total_sessoes),
        "rent_per_day": rent_per_day,
        "total_amount": total_amount,
        "total_presencas": int(total_presencas),
        "avg_attendance": (float(total_presencas) / float(total_sessoes)) if total_sessoes else 0.0,
        "unique_players": len(players_totals),
        "cost_per_attendance": (total_amount / float(total_presencas)) if total_presencas else 0.0,
    }

    return render_template(
        "index.html",
        title="Dashboard",
        report=report,
        month_str=month_str,            # "" quando ano inteiro
        sessions=period_sessions,       # [(sid, 'YYYY-MM-DD', [(pid, name), ...]), ...]
        players_totals=players_totals   # para o quadro "Por jogador"
    )

@app.route("/players", methods=["GET", "POST"])
def players():
    db = get_db()
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        if not name:
            flash("Nome é obrigatório.", "warning")
            return redirect(url_for("players"))
        try:
            db.execute("INSERT INTO players (name) VALUES (?)", (name,))
            db.commit()
            flash("Jogador cadastrado.", "success")
        except sqlite3.IntegrityError:
            flash("Jogador já existe.", "warning")
        return redirect(url_for("players"))

    rows = db.execute("SELECT id, name FROM players ORDER BY name ASC").fetchall()
    return render_template(
        "players.html",
        title="Jogadores",
        players=[(r["id"], r["name"]) for r in rows],
    )

@app.post("/players/<int:pid>/delete")
def players_delete(pid):
    db = get_db()
    db.execute("DELETE FROM players WHERE id = ?", (pid,))
    db.commit()
    flash("Jogador removido.", "success")
    return redirect(url_for("players"))

@app.route("/sessions", methods=["GET", "POST"])
def sessions():
    db = get_db()

    if request.method == "POST":
        dt = (request.form.get("date") or "").strip()
        if not dt:
            flash("Data da sessão é obrigatória.", "warning")
            return redirect(url_for("sessions"))

        cur = db.execute("INSERT INTO sessions (date) VALUES (?)", (dt,))
        sid = cur.lastrowid

        selected = request.form.getlist("players")
        for pid in selected:
            try:
                db.execute(
                    "INSERT OR IGNORE INTO session_players (session_id, player_id) VALUES (?, ?)",
                    (sid, int(pid)),
                )
            except Exception:
                pass

        db.commit()
        flash("Sessão registrada.", "success")
        return redirect(url_for("sessions"))

    # GET
    year, month = get_period_from_args()
    sessions_list, month_str = list_sessions(db, year, month)
    players_list = list_players(db)

    return render_template(
        "sessions.html",
        title="Sessões",
        players=players_list,
        sessions=sessions_list,
        month_str=month_str
    )

@app.post("/sessions/<int:sid>/delete")
def sessions_delete(sid):
    db = get_db()
    db.execute("DELETE FROM session_players WHERE session_id = ?", (sid,))
    db.execute("DELETE FROM sessions WHERE id = ?", (sid,))
    db.commit()
    flash("Sessão apagada.", "success")
    return redirect(url_for("sessions"))

# -------- Export CSV --------
@app.get("/export_csv")
def export_csv():
    """Exporta sessões do período em CSV (id, data, qtd_presentes, nomes)."""
    db = get_db()
    year, month = get_period_from_args()
    sessions_list, _ = list_sessions(db, year, month)

    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["session_id", "date", "attendees_count", "attendees"])
    for sid, sdate, attendees in sessions_list:
        names = [n for (_pid, n) in attendees]
        w.writerow([sid, sdate, len(names), ", ".join(names)])

    fname = f"sessoes_{year}-{month:02d}.csv" if month else f"sessoes_{year}.csv"
    return Response(
        out.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={fname}"}
    )

# -------- WhatsApp --------
@app.get("/whatsapp")
def whatsapp():
    """Gera texto do relatório e abre o WhatsApp (wa.me)."""
    db = get_db()
    year, month = get_period_from_args()

    where_sql_s, where_params_s = _period_clause("sessions", year, month)
    total_sessoes = db.execute(
        f"SELECT COUNT(*) c FROM sessions WHERE {where_sql_s}",
        where_params_s,
    ).fetchone()["c"]

    where_sql_sp, where_params_sp = _period_clause("s", year, month)
    total_presencas = db.execute(
        f"""
        SELECT COUNT(*) c
        FROM session_players sp
        JOIN sessions s ON s.id = sp.session_id
        WHERE {where_sql_sp}
        """,
        where_params_sp,
    ).fetchone()["c"]

    rent = float(app.config["RENT_PER_DAY"])
    total_amount = float(total_sessoes) * rent
    avg_att = (float(total_presencas) / float(total_sessoes)) if total_sessoes else 0.0
    cost_per = (total_amount / float(total_presencas)) if total_presencas else 0.0

    periodo = f"{_month_pt_br(month)}/{year}" if month else f"{year}"
    msg = (
        f"Relatório {periodo}\n"
        f"Sessões: {int(total_sessoes)}\n"
        f"Aluguel/dia: R$ {rent:.2f}\n"
        f"Total período: R$ {total_amount:.2f}\n"
        f"Presenças: {int(total_presencas)}\n"
        f"Média por sessão: {avg_att:.2f}\n"
        f"Custo por presença: R$ {cost_per:.2f}"
    )

    return redirect("https://wa.me/?text=" + quote(msg))

# ---------------------------------------
# Main
# ---------------------------------------
if __name__ == "__main__":
    # Cria DB na primeira execução
    if not os.path.exists(APP_DB):
        with app.app_context():
            init_db()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=True)
