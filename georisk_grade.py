"""
GeoRisk-RS — chuva estimada em grade (MERGE/CPTEC-INPE)
========================================================

POR QUE ESTE MÓDULO EXISTE
--------------------------
A rede de pluviômetros é esparsa, e a consequência não era "menos precisão":
era **conclusão errada**. Em `_carregar_series_alinhadas` a regra é "ausência
de registro é ausência de chuva acumulada no passo" — correta para um posto
que existe e não registrou nada, e desastrosa para um ponto que não tem posto
nenhum. A série vira zeros, e o modelo conclui que não choveu.

Foi exatamente o que aconteceu em Encantado: o rio subiu 600 cm e a análise
registrou 0,0 mm de chuva local. Não houve falha de leitura — **não há
pluviômetro ali**. Medido nos 9 dias dos eventos de novembro, a grade atribui
38,0 mm a 04/11, 27,0 a 20/11 e 45,4 a 21/11 naquele ponto.

Cobertura medida: 520 estações do cadastro não têm NENHUMA medição de chuva,
e a grade cobre todas.

O QUE É O MERGE
---------------
Produto operacional do CPTEC/INPE: satélite GPM **calibrado contra a rede de
pluviômetros brasileira**. Não é previsão — é estimativa do que já caiu, o que
o põe do lado da observação, não do prognóstico. Grade de ~10 km, GRIB2.

QUALIDADE MEDIDA, E A ARMADILHA QUE QUASE A ESCONDEU
-----------------------------------------------------
Comparando a grade com os pluviômetros reais (1.786 pares estação-dia):

    janela do pluviômetro          r        viés
    dia-calendário local          0,167   +0,7 mm     <- comparação errada
    deslocada de -15 h            0,712   +0,4 mm     <- comparação certa

O MERGE diário acumula **12Z a 12Z**, não meia-noite a meia-noite. Somando
dia-calendário local a comparação mede desalinhamento, não qualidade — e o
produto pareceria imprestável (r=0,17) quando na verdade tem r=0,71 e viés
nulo. E −15 h do início do dia local (00:00 BRT = 03:00 UTC) é precisamente
12Z–12Z: o dado confirmou a convenção documentada sozinho.

Fica registrado porque é o tipo de erro que descarta uma fonte boa em
silêncio.

AS TRÊS REGRAS DESTE MÓDULO
---------------------------
1. Grandeza SEPARADA (`chuva_grade`). Nunca sobrescreve `chuva` medida. A
   distinção sobrevive no banco e pode ser auditada depois.
2. O pluviômetro MANDA. A grade só preenche onde não há medição. O projeto
   não troca dado real por estimativa.
3. Estimativa é rotulada como estimativa. A regra do projeto é "onde a fonte
   não publica, aparece Sem dado" — a grade não revoga isso, ela acrescenta
   uma camada com procedência e erro próprios.
"""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

CAMINHO_BANCO_PADRAO = str(Path(__file__).with_name("georisk_rs.db"))

BASE_MERGE = "https://ftp.cptec.inpe.br/modelos/tempo/MERGE/GPM"

# O banco guarda hora LOCAL ingênua (UTC−3). Confirmado pelo teste de
# alinhamento: o deslocamento ótimo de −15 h só fecha com 12Z–12Z se os
# carimbos do banco forem locais.
FUSO_LOCAL_HORAS = -3

GRANDEZA = "chuva_grade"

# Teto de arquivos por rodada. Cada GRIB2 horário tem ~83 KB; 72 arquivos são
# ~6 MB e 3 dias de cobertura, o que basta para alimentar um evento sem
# transformar a coleta de 15 min numa maratona de download.
LIMITE_ARQUIVOS_POR_RODADA = 72

# Acima disto a grade é tratada como leitura absurda e descartada. O maior
# acumulado horário já registrado no Brasil está bem abaixo.
CHUVA_HORARIA_MAXIMA_MM = 200.0


def _conectar(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect(db_path, timeout=30)


def url_horaria(instante_utc: datetime) -> str:
    """Endereço do GRIB2 horário do MERGE para uma hora UTC."""
    return (
        f"{BASE_MERGE}/HOURLY/{instante_utc:%Y}/{instante_utc:%m}/"
        f"{instante_utc:%d}/MERGE_CPTEC_{instante_utc:%Y%m%d%H}.grib2"
    )


def estacoes_com_posicao(db_path: str = CAMINHO_BANCO_PADRAO) -> pd.DataFrame:
    with _conectar(db_path) as con:
        return pd.read_sql_query(
            "SELECT id, nome, lat, lon FROM estacao "
            "WHERE lat IS NOT NULL AND lon IS NOT NULL",
            con,
        )


def estacoes_sem_pluviometro(db_path: str = CAMINHO_BANCO_PADRAO) -> set[str]:
    """Estações cujo nível é medido mas cuja chuva ninguém mede.

    São as que a grade existe para atender. Uma estação COM pluviômetro não
    entra: dado real não é trocado por estimativa.
    """
    with _conectar(db_path) as con:
        com_chuva = pd.read_sql_query(
            "SELECT DISTINCT id_estacao FROM serie WHERE grandeza='chuva'", con
        )["id_estacao"]
        todas = pd.read_sql_query(
            "SELECT id FROM estacao WHERE lat IS NOT NULL AND lon IS NOT NULL", con
        )["id"]
    return set(todas) - set(com_chuva)


def criar_schema(db_path: str = CAMINHO_BANCO_PADRAO) -> None:
    """A tabela `serie` já serve; só garante o índice que a consulta usa."""
    with _conectar(db_path) as con:
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_serie_grandeza_data "
            "ON serie (grandeza, datahora)"
        )
        con.commit()


def horas_ja_coletadas(db_path: str = CAMINHO_BANCO_PADRAO) -> set[str]:
    with _conectar(db_path) as con:
        linhas = con.execute(
            "SELECT DISTINCT datahora FROM serie WHERE grandeza = ?", (GRANDEZA,)
        ).fetchall()
    return {l[0] for l in linhas}


def _amostrar_grib(caminho: Path, est: pd.DataFrame) -> dict[str, float]:
    """Valor da grade no ponto de cada estação.

    O rasterio traz o GDAL embutido nas wheels modernas e lê GRIB2 sem
    instalação de sistema — é o mesmo caminho que `georisk_relevo` já usa.
    """
    import rasterio

    pontos = [(float(r.lon), float(r.lat)) for r in est.itertuples()]
    with rasterio.open(caminho) as src:
        amostras = list(src.sample(pontos, 1))

    saida: dict[str, float] = {}
    for r, v in zip(est.itertuples(), amostras):
        valor = float(v[0])
        if not np.isfinite(valor):
            continue
        if valor < 0:
            # Fora do domínio da grade e sentinelas saem como negativos.
            continue
        if valor > CHUVA_HORARIA_MAXIMA_MM:
            continue
        saida[r.id] = valor
    return saida


def coletar_grade(
    db_path: str = CAMINHO_BANCO_PADRAO,
    horas_atras: int = 72,
    limite_arquivos: int = LIMITE_ARQUIVOS_POR_RODADA,
    somente_sem_pluviometro: bool = False,
    verboso: bool = True,
    inicio_utc: datetime | None = None,
    fim_utc: datetime | None = None,
) -> dict:
    """Baixa as horas do MERGE que faltam e grava como `chuva_grade`.

    Incremental de propósito: consulta o que já está no banco e só busca o
    que falta. Uma rodada de coleta não deve rebaixar 72 arquivos para
    reconfirmar o que já tem.
    """
    criar_schema(db_path)
    est = estacoes_com_posicao(db_path)
    if somente_sem_pluviometro:
        alvo = estacoes_sem_pluviometro(db_path)
        est = est[est["id"].isin(alvo)]
    if est.empty:
        return {"arquivos": 0, "registros": 0, "estacoes": 0, "avisos": ["sem estações"]}

    ja = horas_ja_coletadas(db_path)

    if inicio_utc is not None:
        # JANELA EXPLÍCITA — para retroalimentar um evento passado.
        #
        # Sem isto, alcançar 04/11 a partir de agora exigiria varrer as ~650
        # horas intermediárias, porque a varredura anda do presente para trás.
        # Seriam centenas de requisições ao INPE para buscar 9 dias.
        fim = fim_utc or (inicio_utc + timedelta(hours=horas_atras))
        candidatas = []
        h = inicio_utc.replace(minute=0, second=0, microsecond=0)
        while h < fim:
            candidatas.append(h)
            h += timedelta(hours=1)
    else:
        agora_utc = datetime.now(timezone.utc).replace(
            minute=0, second=0, microsecond=0, tzinfo=None
        )
        # O MERGE horário sai com algumas horas de latência; começar na hora
        # corrente só renderia 404 em sequência.
        agora_utc -= timedelta(hours=3)
        candidatas = [agora_utc - timedelta(hours=a) for a in range(horas_atras)]

    pendentes: list[datetime] = []
    for h_utc in candidatas:
        h_local = h_utc + timedelta(hours=FUSO_LOCAL_HORAS)
        if h_local.strftime("%Y-%m-%d %H:%M:%S") in ja:
            continue
        pendentes.append(h_utc)
        if len(pendentes) >= limite_arquivos:
            break

    avisos: list[str] = []
    registros = 0
    arquivos = 0
    vistos: set[str] = set()
    sessao = requests.Session()
    sessao.headers.update({"User-Agent": "GeoRisk-RS/1.0 (pesquisa hidrologica)"})

    with tempfile.TemporaryDirectory(prefix="merge_") as tmp:
        for h_utc in pendentes:
            url = url_horaria(h_utc)
            destino = Path(tmp) / f"m_{h_utc:%Y%m%d%H}.grib2"
            try:
                resp = sessao.get(url, timeout=60)
                if resp.status_code != 200 or len(resp.content) < 1000:
                    avisos.append(f"{h_utc:%Y-%m-%d %H}Z: HTTP {resp.status_code}")
                    continue
                destino.write_bytes(resp.content)
                valores = _amostrar_grib(destino, est)
            except Exception as exc:
                avisos.append(f"{h_utc:%Y-%m-%d %H}Z: {type(exc).__name__}")
                continue
            finally:
                destino.unlink(missing_ok=True)

            if not valores:
                continue
            h_local = (h_utc + timedelta(hours=FUSO_LOCAL_HORAS)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            with _conectar(db_path) as con:
                con.executemany(
                    "INSERT OR REPLACE INTO serie "
                    "(id_estacao, grandeza, datahora, valor, unidade) "
                    "VALUES (?, ?, ?, ?, 'mm')",
                    [(eid, GRANDEZA, h_local, v) for eid, v in valores.items()],
                )
                con.commit()
            registros += len(valores)
            vistos.update(valores)
            arquivos += 1
            if verboso:
                print(f"  {h_utc:%Y-%m-%d %H}Z -> {h_local} local: "
                      f"{len(valores)} estações, máx {max(valores.values()):.1f} mm")

    return {
        "arquivos": arquivos,
        "registros": registros,
        "estacoes": len(vistos),
        "pendentes": len(pendentes),
        "avisos": avisos,
    }


def conferir_contra_pluviometros(
    db_path: str = CAMINHO_BANCO_PADRAO, dias: int = 30
) -> dict:
    """Mede a grade contra os postos reais, onde os dois existem.

    É a guarda que torna a estimativa defensável: só se usa o que se mediu.
    Roda sobre o acumulado DIÁRIO, porque é nessa escala que o produto é
    calibrado — e compara na janela 12Z–12Z, não no dia-calendário.
    """
    corte = (datetime.now() - timedelta(days=dias)).strftime("%Y-%m-%d %H:%M:%S")
    with _conectar(db_path) as con:
        bruto = pd.read_sql_query(
            "SELECT id_estacao, grandeza, datahora, valor FROM serie "
            "WHERE grandeza IN ('chuva', ?) AND datahora >= ?",
            con, params=(GRANDEZA, corte), parse_dates=["datahora"],
        )
    if bruto.empty:
        return {"n": 0, "motivo": "sem dado no período"}

    bruto = bruto[bruto["valor"].between(0, 400)]
    # Janela 12Z–12Z expressa em hora local: começa às 09:00 do dia anterior.
    bruto["janela"] = (
        bruto["datahora"] - pd.Timedelta(hours=9)
    ).dt.strftime("%Y-%m-%d")

    diario = (
        bruto.groupby(["id_estacao", "janela", "grandeza"])["valor"]
        .sum().unstack("grandeza")
    )
    if "chuva" not in diario or GRANDEZA not in diario:
        return {"n": 0, "motivo": "falta uma das duas séries"}

    par = diario.dropna(subset=["chuva", GRANDEZA])
    if len(par) < 30:
        return {"n": int(len(par)), "motivo": "poucos pares"}

    grade = par[GRANDEZA].to_numpy(float)
    posto = par["chuva"].to_numpy(float)
    r = float(np.corrcoef(grade, posto)[0, 1])
    chuvoso = par[par["chuva"] >= 10]
    return {
        "n": int(len(par)),
        "r": round(r, 3),
        "vies_mm_dia": round(float((grade - posto).mean()), 2),
        "mae_mm_dia": round(float(np.abs(grade - posto).mean()), 2),
        "n_chuvoso": int(len(chuvoso)),
        "r_chuvoso": (
            round(float(np.corrcoef(
                chuvoso[GRANDEZA], chuvoso["chuva"])[0, 1]), 3)
            if len(chuvoso) > 10 else None
        ),
        "estacoes": int(par.index.get_level_values(0).nunique()),
    }


if __name__ == "__main__":
    import argparse
    import json

    ap = argparse.ArgumentParser(
        description="Chuva estimada em grade (MERGE/CPTEC) para o GeoRisk-RS."
    )
    ap.add_argument("--coletar", action="store_true", help="baixar as horas que faltam")
    ap.add_argument("--conferir", action="store_true",
                    help="medir a grade contra os pluviômetros reais")
    ap.add_argument("--horas", type=int, default=72)
    ap.add_argument("--limite", type=int, default=LIMITE_ARQUIVOS_POR_RODADA)
    ap.add_argument("--banco", default=CAMINHO_BANCO_PADRAO)
    ap.add_argument("--inicio", help="janela explicita, UTC: AAAA-MM-DD[THH]")
    ap.add_argument("--fim", help="fim da janela, UTC")
    args = ap.parse_args()

    def _quando(txt):
        if not txt:
            return None
        for f in ("%Y-%m-%dT%H", "%Y-%m-%d %H", "%Y-%m-%d"):
            try:
                return datetime.strptime(txt, f)
            except ValueError:
                continue
        raise SystemExit(f"data ilegivel: {txt!r}")

    if args.coletar:
        print(f"Baixando MERGE/CPTEC (até {args.limite} arquivos)…")
        resumo = coletar_grade(args.banco, horas_atras=args.horas,
                               limite_arquivos=args.limite,
                               inicio_utc=_quando(args.inicio),
                               fim_utc=_quando(args.fim))
        print(json.dumps(resumo, indent=2, ensure_ascii=False)[:1500])

    if args.conferir:
        print("\nConferindo a grade contra os pluviômetros reais…")
        print(json.dumps(conferir_contra_pluviometros(args.banco),
                         indent=2, ensure_ascii=False))

    if not args.coletar and not args.conferir:
        ap.print_help()
