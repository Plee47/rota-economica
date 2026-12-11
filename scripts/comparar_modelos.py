"""Vale a complexidade? O gradiente contra desafiantes simples, no mesmo backtest de produção.

Roda no seu computador, sem Databricks, com a gold semanal por estado que o site já usa:

    python scripts/comparar_modelos.py                       # usa dados/site/precos_uf.parquet
    python scripts/comparar_modelos.py caminho/da/gold.parquet

Imprime uma tabela em Markdown, pronta para o README. Os desafiantes ficam aqui, e não no pacote,
porque não vão para produção: servem só para medir se o modelo de produção se paga.
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.linear_model import QuantileRegressor, Ridge

from rota_economica.previsao import avaliacao, dados
from rota_economica.previsao.job import ORIGENS_BACKTEST, RETREINO_SEMANAS
from rota_economica.previsao.modelos import QUANTIS, Gradiente, Ingenuo

# As variáveis que mais explicam o preço: a variação do próprio estado e a do resto do país.
POUCAS = ["var_1", "var_4", "brasil_var_1", "brasil_var_2", "brasil_var_4", "desvio_brasil"]
RECENTE = pd.Timedelta(weeks=104)


def _recentes(ex: pd.DataFrame, janela: pd.Timedelta) -> pd.DataFrame:
    return ex[ex["semana"] > ex["semana"].max() - janela]


@dataclass
class IngenuoRecente:
    """O preço de hoje, com o intervalo medido só nos últimos 2 anos (e não desde 2004)."""

    _q: dict[int, tuple[float, float]] = field(default_factory=dict)

    def treinar(self, ex: pd.DataFrame) -> IngenuoRecente:
        for h, g in _recentes(ex.dropna(subset=["alvo"]), RECENTE).groupby("horizonte"):
            self._q[int(h)] = (g["alvo"].quantile(0.1), g["alvo"].quantile(0.9))
        return self

    def prever(self, o: pd.DataFrame) -> pd.DataFrame:
        q = o["horizonte"].map(lambda h: self._q[int(h)])
        return pd.DataFrame(
            {"previsao": 0.0, "p10": [a for a, _ in q], "p90": [b for _, b in q]}, index=o.index
        )


@dataclass
class Linear:
    """Uma regressão linear por horizonte, com poucas variáveis.

    O intervalo vem dos resíduos dos últimos 2 anos.
    """

    _m: dict = field(default_factory=dict)

    def treinar(self, ex: pd.DataFrame) -> Linear:
        ex = ex.dropna(subset=["alvo"])
        for h, g in ex.groupby("horizonte"):
            m = Ridge(alpha=1e-4).fit(g[POUCAS].fillna(0.0), g["alvo"])
            r = _recentes(g.assign(r=g["alvo"] - m.predict(g[POUCAS].fillna(0.0))), RECENTE)["r"]
            self._m[int(h)] = (m, r.quantile(0.1), r.quantile(0.9))
        return self

    def prever(self, o: pd.DataFrame) -> pd.DataFrame:
        saida = pd.DataFrame(index=o.index, columns=["previsao", "p10", "p90"], dtype=float)
        for h, g in o.groupby("horizonte"):
            m, a, b = self._m[int(h)]
            p = m.predict(g[POUCAS].fillna(0.0))
            saida.loc[g.index, ["previsao", "p10", "p90"]] = np.column_stack([p, p + a, p + b])
        return saida


@dataclass
class LinearQuantil:
    """Regressão linear de quantil (mediana, 10% e 90%), a versão linear do gradiente.

    O ajuste exato é lento: treina numa amostra fixa de 20 mil exemplos dos últimos 5 anos.
    """

    amostra: int = 20_000
    _m: dict = field(default_factory=dict)

    def treinar(self, ex: pd.DataFrame) -> LinearQuantil:
        ex = _recentes(ex.dropna(subset=["alvo"]), pd.Timedelta(weeks=260))
        ex = ex.sample(min(self.amostra, len(ex)), random_state=7)
        x = ex[[*POUCAS, "horizonte"]].fillna(0.0)
        for nome, q in QUANTIS.items():
            self._m[nome] = QuantileRegressor(quantile=q, alpha=0.0, solver="highs").fit(
                x, ex["alvo"]
            )
        return self

    def prever(self, o: pd.DataFrame) -> pd.DataFrame:
        x = o[[*POUCAS, "horizonte"]].fillna(0.0)
        s = pd.DataFrame({n: m.predict(x) for n, m in self._m.items()}, index=o.index)
        ordenados = np.sort(s[["p10", "previsao", "p90"]].to_numpy(), axis=1)
        s["p10"], s["previsao"], s["p90"] = ordenados.T
        return s


MODELOS = [
    ("Base ingênua (produção)", Ingenuo, 1),
    ("Base ingênua, intervalo dos últimos 2 anos", IngenuoRecente, 1),
    ("Regressão linear, 6 variáveis", Linear, RETREINO_SEMANAS),
    ("Regressão linear de quantil, 6 variáveis", LinearQuantil, RETREINO_SEMANAS),
    ("Gradiente (produção)", Gradiente, RETREINO_SEMANAS),
]


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    caminho = Path(argv[0]) if argv else Path("dados/site/precos_uf.parquet")
    s = dados.series(pd.read_parquet(caminho))
    origens = list(sorted(s["semana"].unique())[-ORIGENS_BACKTEST - max(dados.HORIZONTES) : -4])
    base = None
    linhas = []
    for nome, fabrica, retreino in MODELOS:
        inicio = time.perf_counter()
        m = avaliacao.metricas(avaliacao.backtest(s, fabrica, origens, retreino))
        segundos = time.perf_counter() - inicio
        base = base or m.mae
        celulas = [nome, f"R$ {m.mae:.4f}", f"{1 - m.mae / base:+.1%}", f"{m.cobertura:.0%}",
                   f"{segundos:.0f} s"]  # fmt: skip
        linhas.append("| " + " | ".join(c.replace(".", ",") for c in celulas) + " |")
        print(f"{nome}: pronto", file=sys.stderr, flush=True)
    print(f"Backtest de {len(origens)} semanas, até {s['semana'].max():%d/%m/%Y}.\n")
    colunas = ["Modelo", "Erro médio por litro", "Erra menos que a base",
               "Intervalo de 80% acerta", "Tempo do backtest"]  # fmt: skip
    print("| " + " | ".join(colunas) + " |")
    print("|---|---|---|---|---|")
    print("\n".join(linhas))
    return 0


if __name__ == "__main__":
    sys.exit(main())
