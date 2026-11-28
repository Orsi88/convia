"""IPF: índice de priorização ferroviária (0 a 100) dos pares sugeridos e dos grupos do corredor Norte-Sul.

Uso: python -m convia.ipf
Lê pares-go.json, corredor-norte-sul.json e o recorte mais recente (acidentes PRF, tráfego DNIT, PIB IBGE).
Frete e custo dos acidentes vêm de src/convia/web/parametros.js, executado pelo Node: uma fonte só para a conta.
Grava data/processed/ipf-v1.json. Decisões em context/ipf.md do projeto (2026-11-25).
"""

from collections import defaultdict
import json
import math
from pathlib import Path
import re
import subprocess
import time
from urllib.request import Request, urlopen

import duckdb

from convia.results import snapshot

VERSION = "1"
# Pesos da versão 1: hipótese de trabalho confirmada pelo usuário; os pesos do DOC-01 não estão no projeto.
WEIGHTS = {"carga": 30, "frete": 25, "seguranca": 25, "trafego": 10, "economia": 10}
REQUIRED = ("carga", "frete", "seguranca")
BUFFER_M = 500  # mesma faixa do painel (nearbyAccidents)
PROCESSED = Path("data/processed")
WEB = Path(__file__).parent / "web"


def percentile(values: dict[str, float]) -> dict[str, float]:
    """Posição percentual de 0 a 100 (empates recebem a média das posições)."""
    ordered = sorted(values, key=values.get)
    if len(ordered) == 1:
        return {ordered[0]: 100.0}
    ranks, i = {}, 0
    while i < len(ordered):
        j = i
        while j + 1 < len(ordered) and values[ordered[j + 1]] == values[ordered[i]]:
            j += 1
        for key in ordered[i:j + 1]:
            ranks[key] = 100 * (i + j) / 2 / (len(ordered) - 1)
        i = j + 1
    return ranks


def score(candidates: dict[str, dict], weights: dict[str, float] = WEIGHTS) -> list[dict]:
    """Ranking: candidatos sem componente obrigatório ficam como insuficientes; opcional ausente redistribui o peso."""
    assert sum(weights.values()) == 100, "pesos precisam somar 100%"
    ranked = {key: c for key, c in candidates.items() if all(c.get(name) is not None for name in REQUIRED)}
    notes = {name: percentile({k: c[name] for k, c in ranked.items() if c.get(name) is not None}) for name in weights}
    rows = []
    for key, c in candidates.items():
        if key not in ranked:
            rows.append({"id": key, "ipf": None, "status": "dados insuficientes",
                         "missing": [n for n in REQUIRED if c.get(n) is None], "values": c})
            continue
        present = [name for name in weights if c.get(name) is not None]
        total = sum(weights[name] for name in present)
        contributions = {name: notes[name][key] * weights[name] / total for name in present}
        rows.append({"id": key, "ipf": round(sum(contributions.values()), 1), "status": "ok",
                     "missing": [n for n in weights if n not in present],
                     "notes": {n: round(notes[n][key], 1) for n in present},
                     "contributions": {n: round(v, 2) for n, v in contributions.items()}, "values": c})
    rows.sort(key=lambda row: (row["ipf"] is None, -(row["ipf"] or 0)))
    for position, row in enumerate(rows, 1):
        row["rank"] = position if row["ipf"] is not None else None
    return rows


def freight(cases: list[dict]) -> tuple[list[float], dict]:
    """Economia por tonelada (meio da faixa) de cada caso e os custos de acidente, pela conta do painel."""
    script = (
        "import { calcular, PARAMETROS } from './parametros.js';"
        "let s='';process.stdin.on('data',d=>s+=d).on('end',()=>{const cases=JSON.parse(s);"
        "console.log(JSON.stringify({economia: cases.map(c=>{const r=calcular({toneladas:1,km:c.km,acidentes:[],"
        "trafego:new Map(),cargaUtil:37,terminais:c.terminais,percentual:100});"
        "return (r.economiaPorT.min+r.economiaPorT.max)/2;}), custo: PARAMETROS.custoAcidente}));});"
    )
    result = subprocess.run(["node", "--input-type=module", "-e", script], input=json.dumps(cases),
                            capture_output=True, text=True, cwd=WEB, check=True, encoding="utf-8")
    payload = json.loads(result.stdout)
    return payload["economia"], payload["custo"]


def route(a: list[float], b: list[float]) -> dict | None:
    url = ("https://routing.openstreetmap.de/routed-car/route/v1/driving/"
           f"{a[0]},{a[1]};{b[0]},{b[1]}?geometries=geojson&overview=full&steps=true&generate_hints=false")
    with urlopen(Request(url, headers={"User-Agent": "CONVIA-academic-project"}), timeout=60) as response:
        routes = json.load(response).get("routes") or []
    if not routes:
        return None
    roads = defaultdict(float)
    for step in (s for leg in routes[0]["legs"] for s in leg["steps"]):
        for ref in (step.get("ref") or "").split(";"):
            if match := re.fullmatch(r"BR-(\d{3})", ref.strip()):
                roads[match.group(1)] += step["distance"] / 1000
    return {"km": routes[0]["distance"] / 1000, "points": routes[0]["geometry"]["coordinates"], "roads": dict(roads)}


def near_route(points: list[list[float]], accidents: list[tuple]) -> list[tuple]:
    """Acidentes a até BUFFER_M da rota (mesma regra de nearbyAccidents no painel)."""
    x_scale, y_scale = 111_195 * math.cos(math.radians(points[0][1])), 111_195
    segments = [(x, y, (x2 - x) * x_scale, (y2 - y) * y_scale) for (x, y), (x2, y2) in zip(points, points[1:])]
    found = []
    for accident in accidents:
        lon, lat = accident[0], accident[1]
        for x, y, dx, dy in segments:
            px, py = (lon - x) * x_scale, (lat - y) * y_scale
            if not (min(0, dx) - BUFFER_M <= px <= max(0, dx) + BUFFER_M
                    and min(0, dy) - BUFFER_M <= py <= max(0, dy) + BUFFER_M):
                continue
            length = dx * dx + dy * dy
            t = max(0.0, min(1.0, (px * dx + py * dy) / length)) if length else 0.0
            if (px - t * dx) ** 2 + (py - t * dy) ** 2 <= BUFFER_M ** 2:
                found.append(accident)
                break
    return found


def road_components(path: dict | None, accidents_db, traffic: dict, ends_uf: set[str], cost: dict) -> dict:
    """Segurança (custo social dos acidentes com vítima por 100 km, Ipea) e tráfego comercial médio nas BRs da rota."""
    if not path:
        return {"km": None, "seguranca": None, "trafego": None, "acidentes": None, "mortes": None}
    lons, lats = [p[0] for p in path["points"]], [p[1] for p in path["points"]]
    rows = accidents_db.execute(
        "SELECT longitude, latitude, classificacao_acidente, mortos, uf FROM records "
        "WHERE longitude BETWEEN ? AND ? AND latitude BETWEEN ? AND ?",
        [min(lons) - 0.01, max(lons) + 0.01, min(lats) - 0.01, max(lats) + 0.01]).fetchall()
    near = near_route(path["points"], rows)
    weight = {"Com Vítimas Fatais": cost["fatal"], "Com Vítimas Feridas": cost["feridos"]}
    social = sum(weight.get(row[2], 0) for row in near)
    # ponytail: a UF de cada trecho vem dos acidentes perto da rota e das pontas; sem geometria no SNV do DNIT.
    ufs = ends_uf | {row[4] for row in near}
    volumes = {br: [traffic[uf, br] for uf in ufs if (uf, br) in traffic] for br in path["roads"]}
    weighted = [(sum(v) / len(v), path["roads"][br]) for br, v in volumes.items() if v]
    km_total = sum(km for _, km in weighted)
    return {
        "km": round(path["km"], 1),
        "seguranca": round(social / path["km"] * 100),
        "trafego": round(sum(v * km for v, km in weighted) / km_total) if km_total else None,
        "acidentes": sum(1 for row in near if row[2] in weight),
        "mortes": sum(row[3] or 0 for row in near),
    }


def main() -> None:
    folder, manifest = snapshot()
    towns = {str(t["id"]): t for t in json.loads((WEB / "municipios-br.json").read_text(encoding="utf-8"))}
    pairs = json.loads((PROCESSED / "pares-go.json").read_text(encoding="utf-8"))
    corridor = json.loads((PROCESSED / "corredor-norte-sul.json").read_text(encoding="utf-8"))
    db = duckdb.connect()
    db.read_parquet(str(folder / "accidents.parquet")).create_view("records")
    traffic = {(uf, br): v for uf, br, v in duckdb.sql(
        f"SELECT uf, br, commercial FROM '{folder / 'traffic.parquet'}'").fetchall()}
    gdp = dict(duckdb.sql(f"SELECT ibge_code, value FROM '{folder / 'economy.parquet'}'").fetchall())
    uf_of = lambda code: towns[code]["uf"]  # noqa: E731

    # Pares: frete com caminhão nas duas pontas (B); grupos do corredor somados por terminal e chegada.
    groups = defaultdict(lambda: {"tonnes": 0.0, "export": 0.0, "domestic": 0.0})
    for g in corridor["groups"]:
        item = groups[g["terminal_id"], g["node_id"]]
        item.update(terminal=g["terminal"], node=g["node"], km=g["km"])
        item["tonnes"] += g["tonnes"]
        item["export" if g["kind"] == "exportação" else "domestic"] += g["tonnes"]
    pair_items = pairs["items"]
    corridor_items = [(k, v) for k, v in groups.items() if v["tonnes"] > 0 and v["km"]]
    cases = [{"km": p["km"], "terminais": "B"} for p in pair_items]
    for _, g in corridor_items:
        cases += [{"km": g["km"], "terminais": "B"}, {"km": g["km"], "terminais": "origem"}]
    economia, cost = freight(cases)

    def build(origin: str, destination: str, tonnes: float, frete: float) -> dict:
        time.sleep(1)  # limite de uso do servidor público do OSRM
        try:
            path = route(towns[origin]["coordinates"], towns[destination]["coordinates"])
        except OSError as error:
            print(f"Rota indisponível {origin}→{destination}: {error}")
            path = None
        road = road_components(path, db, traffic, {uf_of(origin), uf_of(destination)}, cost)
        pib = gdp.get(origin), gdp.get(destination)
        return {"carga": round(tonnes), "frete": round(frete, 2), **road,
                "economia": pib[0] + pib[1] if None not in pib else None}

    pair_candidates, pair_info = {}, {}
    for p, frete in zip(pair_items, economia):
        key = f"{p['origin']}-{p['destination']}"
        pair_candidates[key] = build(p["origin"], p["destination"], p["tonnes"], frete)
        pair_info[key] = {"name": f"{towns[p['origin']]['name']} → {towns[p['destination']]['name']}",
                          "origin": p["origin"], "destination": p["destination"], "product": p["product"]}
    corridor_candidates, corridor_info = {}, {}
    for i, ((terminal, node), g) in enumerate(corridor_items):
        domestic, export = economia[len(pair_items) + 2 * i: len(pair_items) + 2 * i + 2]
        frete = (domestic * g["domestic"] + export * g["export"]) / g["tonnes"]  # média ponderada pela carga
        key = f"{terminal}-{node}"
        corridor_candidates[key] = build(terminal, node, g["tonnes"], frete)
        corridor_candidates[key]["km"] = g["km"]
        corridor_info[key] = {"name": f"{g['terminal']} → {g['node']}", "export_share": round(g["export"] / g["tonnes"], 3)}

    def table(candidates, info):
        return [{**info[row["id"]], **row} for row in score(candidates)]

    (PROCESSED / f"ipf-v{VERSION}.json").write_text(json.dumps({
        "version": VERSION, "weights": WEIGHTS, "required": list(REQUIRED), "normalization": "posição percentual",
        "weights_status": "hipótese de trabalho (pesos do DOC-01 não disponíveis)",
        "database_version": folder.name, "parameters": "src/convia/web/parametros.js",
        "components": {
            "carga": "t/ano · PNL 2050, base 2023 (corredor: soma com exportações, porto pelo Comex Stat 2023)",
            "frete": "R$/t, meio da faixa · Conab ago/2026, ANTT 2024; pares e carga interna com caminhão nas duas pontas",
            "seguranca": "custo social (Ipea) dos acidentes com vítima a 500 m da rota, por 100 km · PRF 2025",
            "trafego": "veículos comerciais/dia, média nas BRs da rota ponderada pela extensão · DNIT 2022",
            "economia": "PIB somado das pontas (R$ mil) · IBGE 2023",
        },
        "pairs": table(pair_candidates, pair_info),
        "corridors": table(corridor_candidates, corridor_info),
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"IPF v{VERSION}: {len(pair_candidates)} pares, {len(corridor_candidates)} grupos de corredor")


if __name__ == "__main__":
    main()
