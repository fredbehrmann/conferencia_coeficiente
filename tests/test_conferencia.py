"""Cenários de aceitação da conferência (dados fictícios) e testes das regras.

Parâmetros de teste explícitos: os padrões da configuração inicial —
divergência com base auxiliar: tolerância relativa 1%, absoluta R$ 1.000,00,
modo "ambas", gravidade alta acima de 20%; variação atípica: 3,0×.
"""

import io
from datetime import datetime
import json
import re
import sqlite3
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from validacao.conferencia import importacao, simulacao
from validacao.conferencia import modelos as cf
from validacao.conferencia.comparacao import RegistroV, comparar, montar_fonte
from validacao.conferencia.consultas import caso_por_chave
from validacao.conferencia.decisao import DecisaoRecusada, decisao_vigente, registrar, situacao_do_caso
from validacao.conferencia.demo import construir, csv_de, dados_iniciais, importar_demo
from validacao.conferencia.dinheiro import diferenca, para_centavos, percentual, reais
from validacao.conferencia.execucao import executar, exigibilidade, expandir_valores
from validacao.conferencia.regras import excede
from validacao.conferencia.web import criar_app
from validacao.db import criar_engine


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    destino = tmp_path_factory.mktemp("demo") / "demo.sqlite"
    relatorio = construir(destino)
    return destino, relatorio


SENHA_TESTE = "Xq7!mR2#vL9pK4wz"


def _entrar(cliente, destino, nome, perfil="ANALISTA", volta="/"):
    """Cria (se preciso) a conta de teste da pessoa e entra com ela."""
    from validacao.conferencia import acesso as contas
    from validacao.modelos import Usuario

    from validacao.db import sem_acento

    login = "t." + re.sub(r"[^a-z0-9]+", ".", sem_acento(nome)).strip(".")
    engine = criar_engine(destino)
    with Session(engine) as session:
        if session.scalar(select(cf.Acesso).where(cf.Acesso.login == login)) is None:
            contas.criar_conta(session, login, nome, perfil, SENHA_TESTE, criado_por="teste", trocar_senha=False)
        else:
            pessoa = session.scalar(select(Usuario).where(Usuario.nome == nome))
            pessoa.perfil = perfil
            session.commit()
    engine.dispose()
    return cliente.post("/login", data={"login": login, "senha": SENHA_TESTE, "volta": volta})


def _caso(destino, ente, ano=2023):
    engine = criar_engine(destino)
    session = Session(engine)
    return session, caso_por_chave(session, ente, ano, "ISS_MUN")


# --------------------------------------------------------------- unidades

def test_centavos_e_formatacao():
    assert para_centavos("10.020.000,00") == 1_002_000_000
    assert para_centavos("1234.56") == 123456
    assert para_centavos(1234.565) == 123457
    assert para_centavos("") is None
    assert para_centavos("(1.000,00)") == -100000
    assert para_centavos("12", escala=1000) == 1_200_000
    assert reais(1_002_000_000) == "R$ 10.020.000,00"
    assert percentual(0.002) == "0,2%"
    assert percentual(None) == "Não calculável"


def test_diferencas_conforme_especificacao():
    d = diferenca(1_600_000_000, 1_000_000_000)
    assert d == {"assinada": 600_000_000, "absoluta": 600_000_000, "percentual": 0.6}
    zero = diferenca(300_000_000, 0)
    assert zero["absoluta"] == 300_000_000 and zero["percentual"] is None


def test_tolerancia_igualdade_com_limite_nao_alerta():
    # exatamente 1% e R$ 1.000: não excede (estritamente maior)
    assert not excede(100_000, 0.01, 1000.0, 0.01, "AMBAS")
    assert excede(100_001, 0.0101, 1000.0, 0.01, "AMBAS")
    assert not excede(2_000_000, 0.002, 1000.0, 0.01, "AMBAS")
    assert excede(2_000_000, 0.002, 1000.0, 0.01, "QUALQUER")
    assert excede(500, None, 1.0, 0.01, "AMBAS")  # percentual não calculável: decide o absoluto


def test_comparabilidade_bruto_liquido():
    dca = montar_fonte("SICONFI_DCA", [RegistroV(1, "SICONFI_DCA", "ISS_TOTAL", "TOTAL", "LIQUIDO", 800, "VALOR")])
    tce = montar_fonte("TCE", [RegistroV(2, "TCE", "ISS_TOTAL", "TOTAL", "BRUTO", 840, "VALOR")])
    assert comparar(dca, tce, "LIQUIDO").situacao == "NAO"
    tce_ded = montar_fonte("TCE", [
        RegistroV(3, "TCE", "ISS_TOTAL", "TOTAL", "BRUTO", 840, "VALOR"),
        RegistroV(4, "TCE", "ISS_OUTRAS_DEDUCOES", "OUTRAS_DEDUCOES", "DEDUCAO", 40, "VALOR"),
    ])
    comp = comparar(dca, tce_ded, "LIQUIDO")
    assert comp.situacao == "SIM" and comp.valor_fonte == 800 and "deduções" in comp.derivacao_fonte


def test_exigibilidade_2026():
    from datetime import datetime

    exigivel, motivo = exigibilidade(2026, datetime(2026, 10, 29))
    assert not exigivel and "30/04/2027" in motivo
    assert exigibilidade(2025, datetime(2026, 10, 29))[0]


# ----------------------------------------------------- cenários de aceitação

def test_cenario_1_divergencia_isolada(demo):
    destino, _ = demo
    session, caso = _caso(destino, 9900101)
    valores = expandir_valores(caso.valores)
    assert caso.valor_principal == 1_000_000_000
    assert round(valores["SIOPS"]["percentual"], 4) == 0.002
    assert round(valores["SIOPE"]["percentual"], 4) == 0.6
    assert valores["SIOPE"]["alertas"] == ["DAX"]
    assert valores["SIOPS"].get("alertas", []) == []
    alertas = session.scalars(select(cf.Alerta).where(cf.Alerta.caso_id == caso.id, cf.Alerta.regra == "DAX")).all()
    assert len(alertas) == 1 and alertas[0].declaracao_b == "SIOPE" and alertas[0].dif_abs == 600_000_000
    assert "R$ 16 milhões" in alertas[0].mensagem and "R$ 10 milhões" in alertas[0].mensagem and "60,0%" in alertas[0].mensagem
    session.close()


def test_cenario_2_ausencia_na_principal(demo):
    destino, _ = demo
    session, caso = _caso(destino, 9900102)
    assert caso.valor_principal is None and caso.valor_proposto is None
    assert "|AUS|" in caso.tipos
    assert "metodologia" in caso.motivo_proposta
    valores = expandir_valores(caso.valores)
    assert valores["SICONFI_DCA"]["estado"] == "AUSENTE"  # célula vazia, não zero
    assert valores["SIOPS"]["original"] == 510_000_000
    session.close()


def test_cenario_3_referencia_zero(demo):
    destino, _ = demo
    session, caso = _caso(destino, 9900103)
    alerta = session.scalar(select(cf.Alerta).where(cf.Alerta.caso_id == caso.id, cf.Alerta.regra == "ZER"))
    assert alerta is not None and alerta.dif_pct is None and alerta.dif_abs == 300_000_000
    assert "não é calculável" in alerta.mensagem
    assert expandir_valores(caso.valores)["SICONFI_DCA"]["estado"] == "ZERO"
    session.close()


def test_cenario_4_conceitos_distintos(demo):
    destino, _ = demo
    session, caso = _caso(destino, 9900104)
    valores = expandir_valores(caso.valores)
    assert valores["TCE"]["comparabilidade"] == "NAO"
    assert "bruto" in valores["TCE"]["motivo"]
    tipos = set(filter(None, caso.tipos.split("|")))
    assert "NCP" in tipos and "DAX" not in tipos  # incompatibilidade identificada, sem conclusão de erro
    assert caso.diagnostico == "SEM_VALIDACAO"
    session.close()


def test_cenario_5_alta_corroborada(demo):
    destino, _ = demo
    session, caso = _caso(destino, 9900105)
    alerta = session.scalar(select(cf.Alerta).where(cf.Alerta.caso_id == caso.id, cf.Alerta.regra == "VAR"))
    assert alerta is not None and alerta.gravidade == 2
    assert "corroborado por" in alerta.mensagem
    assert caso.valor_principal == 650_000_000 and caso.valor_proposto == 650_000_000  # preservado
    session.close()


def test_cenario_6_retificacao_apos_decisao(demo):
    destino, relatorio = demo
    assert relatorio["retificacao"]["novas_versoes"] == 1
    session, caso = _caso(destino, 9900106)
    decisao = decisao_vigente(session, 9900106, 2023, "ISS_MUN")
    assert decisao.valor_adotado == 700_000_000  # versão analisada
    assert caso.valor_principal == 770_000_000  # novo valor apresentado
    assert situacao_do_caso(caso, decisao) == "REANALISE"
    analisados = json.loads(decisao.registros_analisados)
    assert analisados["SICONFI_DCA"]["versao"] == 1
    registros = session.scalars(select(cf.Registro).where(cf.Registro.id_ente == 9900106, cf.Registro.exercicio == 2023,
                                                          cf.Registro.declaracao_id == "SICONFI_DCA", cf.Registro.componente_id == "ISS_MUN")).all()
    assert sorted((r.versao, r.vigente) for r in registros) == [(1, False), (2, True)]
    assert "|RET|" in caso.tipos
    session.close()


def test_cenario_7_reimportacao_identica(demo):
    destino, relatorio = demo
    assert relatorio["reimportacao"]["situacao"] == "JA_IMPORTADO"
    engine = criar_engine(destino)
    with Session(engine) as session:
        antes = session.scalar(select(func.count()).select_from(cf.Registro))
        lotes_antes = session.scalar(select(func.count()).select_from(cf.Lote))
        decisoes_antes = session.scalar(select(func.count()).select_from(cf.DecisaoCaso))
        r = importar_demo(session, "SIOPS", csv_de(dados_iniciais()["SIOPS"]), "FICTICIO_SIOPS.csv")
        session.commit()
        assert r["situacao"] == "JA_IMPORTADO"
        assert session.scalar(select(func.count()).select_from(cf.Registro)) == antes
        assert session.scalar(select(func.count()).select_from(cf.Lote)) == lotes_antes
        assert session.scalar(select(func.count()).select_from(cf.DecisaoCaso)) == decisoes_antes
        # mesmo conteúdo com outro nome/cabeçalho: valores iguais aos vigentes não duplicam
        outro = csv_de(dados_iniciais()["SIOPS"]).replace(b"ISS", b"ISS")
        r2 = importacao.importar(session, importacao.ler("outro_nome.csv", outro + b"\n"), importacao.Mapeamento(
            declaracao="SIOPS", componente="ISS_MUN", aba="CSV", linha_cabecalho=1, coluna_ente="COD_IBGE",
            coluna_exercicio="ANO", exercicio_fixo=None,
            campos=[importacao.CampoValor("ISS", "ISS_TOTAL", "TOTAL", "LIQUIDO")], ficticio=True), "teste")
        session.commit()
        assert r2["novos"] == 0 and r2["novas_versoes"] == 0 and r2["repetidos"] > 0
        assert session.scalar(select(func.count()).select_from(cf.Registro)) == antes


def test_cenario_8_decisao_persistente(demo, tmp_path):
    destino, _ = demo
    app = criar_app(destino)
    with TestClient(app) as cliente:
        _entrar(cliente, destino, "Teste", "ANALISTA", "/")
        session, caso = _caso(destino, 9900103)
        session.close()
        resposta = cliente.post(f"/caso/{caso.id}/decidir", data={"acao": "ADOTAR_FONTE", "justificativa": ""})
        assert resposta.status_code == 400 and "justificativa" in resposta.json()["erro"]
        registro = expandir_valores(caso.valores)["SIOPS"]["registro"]
        resposta = cliente.post(f"/caso/{caso.id}/decidir", data={
            "acao": "ADOTAR_FONTE", "registro_id": str(registro),
            "justificativa": "DCA declarou zero por erro de preenchimento; SIOPS e SIOPE coincidem (teste).",
            "evidencias": "Documento fictício",
        })
        assert resposta.json()["ok"]
    # "recarregar a aplicação": nova instância, nova conexão
    app2 = criar_app(destino)
    with TestClient(app2) as cliente:
        _entrar(cliente, destino, "Outra pessoa", "REVISOR", "/")
        pagina = cliente.get(f"/caso/{caso.id}?parcial=1").text
        assert "DCA declarou zero por erro de preenchimento" in pagina
        assert "Teste" in pagina and "Valor ajustado" in pagina
    conexao = sqlite3.connect(destino)
    linha = conexao.execute("select valor_adotado, declaracao_adotada, usuario from cf_decisao where id_ente=9900103 and vigente=1").fetchone()
    assert linha == (300_000_000, "SIOPS", "Teste")


def test_parametro_novo_nao_apaga_decisoes(demo):
    destino, _ = demo
    engine = criar_engine(destino)
    with Session(engine) as session:
        antes = session.scalar(select(func.count()).select_from(cf.DecisaoCaso))
        caso_antes = caso_por_chave(session, 9900101, 2023, "ISS_MUN")
        situacao_antes = situacao_do_caso(caso_antes, decisao_vigente(session, 9900101, 2023, "ISS_MUN"))
        conjunto = session.scalar(select(cf.ConjuntoRegras).where(cf.ConjuntoRegras.vigente.is_(True)))
        config = json.loads(conjunto.parametros)
        config["regras"]["DAX"]["parametros"]["tolerancia_relativa"] = 0.7
        conjunto.vigente = False
        session.add(cf.ConjuntoRegras(criado_em=conjunto.criado_em, criado_por="teste", parametros=json.dumps(config), vigente=True))
        session.commit()
    executar(engine, "teste")
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(cf.DecisaoCaso)) == antes
        caso = caso_por_chave(session, 9900101, 2023, "ISS_MUN")
        assert "DAX" not in caso.tipos  # 60% < 70%
        decisao = decisao_vigente(session, 9900101, 2023, "ISS_MUN")
        # mudar parâmetro não muda a situação da análise (só novos dados mudam)
        assert decisao is not None and situacao_do_caso(caso, decisao) == situacao_antes


def test_interface_central_filtros_e_exportacao(demo):
    destino, _ = demo
    with TestClient(criar_app(destino)) as cliente:
        assert cliente.get("/", follow_redirects=False).status_code == 303
        _entrar(cliente, destino, "Leitor", "ANALISTA", "/")
        pagina = cliente.get("/").text
        assert "DADOS FICTÍCIOS" in pagina
        assert "Fictício C" in pagina and "Fictício G" not in pagina  # somente casos com alerta
        todos = cliente.get("/?enviado=1&q=9900107").text
        assert "Fictício G" in todos
        filtrado = cliente.get("/?enviado=1&somente_alerta=1&tipo=ZER").text
        assert "Fictício C" in filtrado and "Fictício B" not in filtrado
        csv = cliente.get("/resultado/exportar?formato=csv&enviado=1&somente_alerta=1").content.decode("utf-8-sig")
        assert csv.splitlines()[0].startswith("execucao;data_corte;codigo_ibge")
        assert "9900103" in csv
        pacote = zipfile.ZipFile(io.BytesIO(cliente.get("/resultado/pacote?enviado=1&q=9900106").content))
        assert {"resultado.csv", "alertas.csv", "decisoes.csv", "registros.csv", "parametros.json", "execucao.json"} <= set(pacote.namelist())
        assert "não" in pacote.read("registros.csv").decode("utf-8-sig")  # versão 1 não vigente presente
        for rota in ("/resultado", "/importar", "/dados", "/cobertura", "/regras", "/fontes"):
            assert cliente.get(rota).status_code == 200, rota


def test_simulador_compara_modelos_sem_gravar_decisoes(demo):
    destino, _ = demo
    engine = criar_engine(destino)
    with Session(engine) as session:
        decisoes_antes = session.scalar(select(func.count()).select_from(cf.DecisaoCaso))
        dados = simulacao.simular(session)
        decisoes_depois = session.scalar(select(func.count()).select_from(cf.DecisaoCaso))
    engine.dispose()
    assert decisoes_depois == decisoes_antes
    assert dados["execucao"] is not None and dados["resumo"]["casos"] > 0
    por_chave = {(l["caso"].id_ente, l["caso"].exercicio): l for l in dados["linhas"] if l["caso"].componente == "ISS_MUN"}
    ausente = por_chave[(9900102, 2023)]
    assert ausente["degraus"]["regra"] == "D2A" and ausente["degraus"]["valor_proposto"] is not None
    assert ausente["evidencia"]["regra"].startswith("E2")
    zero = por_chave[(9900103, 2023)]
    assert zero["degraus"]["valor_proposto"] == 300_000_000
    assert zero["evidencia"]["valor_proposto"] == 300_000_000
    assert "total_evidencia_potencial" in dados["resumo"]
    assert all("valor_aprovado" in l["evidencia"] for l in dados["linhas"])
    assert dados["resumo"]["automaticas_degraus"] + dados["resumo"]["pendentes_degraus"] == dados["resumo"]["casos"]
    csv = simulacao.exportar_csv(dados, simulacao.FiltrosSimulador(diferenca=""))
    assert csv.startswith(b"\xef\xbb\xbf") and b"degraus_valor" in csv and b"evidencia_valor" in csv


def _entrada_modelo2(valores, *, capital=False, esfera="MUNICIPIO", tipos=()):
    return simulacao.EntradaCaso(
        id=1, id_ente=9900999, nome_ente="Caso calibrado", uf="BA", esfera=esfera, capital=capital,
        exercicio=2023, componente="ISS_MUN", situacao_exercicio="EXIGIVEL", diagnostico="ALERTA",
        principal="SICONFI_DCA", valor_principal=valores["SICONFI_DCA"]["original"],
        estado_principal="VALOR", confianca=2, confianca_motivo="", tipos=set(tipos),
        maior_dif_abs=0, valores=valores,
    )


def _contexto(**campos):
    return simulacao.ContextoEvidencia(**campos)


def test_modelo2_pesos_de_independencia():
    assert simulacao.peso_evidencia(["SIOPE", "SIOPS"]) == 1.25  # mesmo declarante: não valem duas fontes
    assert simulacao.peso_evidencia(["SIOPE"]) == 0.75
    assert simulacao.peso_evidencia(["SIOPE", "SIOPS", "TCE", "SICONFI_RREO", "SICONFI_MSC"]) == 3.0
    so_autodeclaradas = simulacao.aplicar_evidencia(_entrada_modelo2({
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SIOPE": _v(100_000_000), "SIOPS": _v(100_000_000),
    }))
    assert so_autodeclaradas["regra"] == "E1B" and so_autodeclaradas["status"] == "AUTOMATICA"
    assert so_autodeclaradas["peso_dca"] == 1.25
    com_tce = simulacao.aplicar_evidencia(_entrada_modelo2({
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SIOPE": _v(100_000_000), "SIOPS": _v(100_000_000),
        "TCE": _v(100_000_000),
    }))
    assert com_tce["regra"] == "E1A" and com_tce["peso_dca"] == 2.25


def test_modelo2_alerta_externo_nao_bloqueia_evidencia_forte():
    valores = {
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA"),
        "SIOPE": _v(100_000_000), "SIOPS": _v(100_000_000), "TCE": _v(100_000_000),
        "SICONFI_RREO": _v(90_000_000, alertas=("TOT",)),
    }
    resultado = simulacao.aplicar_evidencia(_entrada_modelo2(valores, tipos=("TOT",)))
    assert resultado["regra"] == "E1A" and resultado["status"] == "AUTOMATICA"


def test_modelo2_alertas_da_validacao_nao_travam_e_v05_trava_a_manutencao():
    # M2.5: escala, negativo, soma das parcelas etc. não impedem mais; só V-05, V-06 e V-11.
    valores = {
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA", alertas=("ESC", "TOT", "REP")),
        "SIOPE": _v(100_000_000), "SIOPS": _v(100_000_000), "TCE": _v(100_000_000),
    }
    resultado = simulacao.aplicar_evidencia(_entrada_modelo2(valores, tipos=("ESC",)))
    assert resultado["regra"] == "E1A" and resultado["status"] == "AUTOMATICA"
    repetido = _contexto(validadores={1: {"V-05": "DCA idêntica à de 2022"}})
    travado = simulacao.aplicar_evidencia(_entrada_modelo2(valores), repetido)
    assert travado["regra"] == "E1A" and travado["status"] == "PENDENTE" and "V-05" in travado["justificativa"]
    assert travado["validadores"] == ["V-05"]


def test_modelo2_validador_da_dca_nao_impede_a_troca():
    valores = {"SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SIOPE": _v(50_000_000), "SIOPS": _v(50_000_000),
               "TCE": _v(50_000_000)}
    resultado = simulacao.aplicar_evidencia(_entrada_modelo2(valores), _contexto(validadores={1: {"V-11": "queda"}}))
    assert resultado["regra"] == "E2D" and resultado["status"] == "AUTOMATICA"


def test_modelo2_evidencia_forte_troca_e_materialidade_pede_visto():
    base = {"SICONFI_DCA": _v(100_000_000, "REFERENCIA")}
    forte = {**base, "SIOPE": _v(50_000_000), "SIOPS": _v(50_100_000), "TCE": _v(50_000_000)}
    sem_porte = simulacao.aplicar_evidencia(_entrada_modelo2(forte))
    assert sem_porte["regra"] == "E2D" and sem_porte["status"] == "AUTOMATICA"  # diferença de 50%, evidência 2,25
    assert sem_porte["valor_proposto"] == 50_000_000 and "nunca média sintética" in sem_porte["formula"]
    contexto = _contexto(receita_media_ente={9900999: 50_000_000}, anos_componente={"ISS_MUN": 7},
                         total_nacional=10**14)
    material = simulacao.aplicar_evidencia(_entrada_modelo2(forte), contexto, politica="M2.6")
    assert material["status"] == "VISTO" and material["valor_aprovado"] == 100_000_000  # fora do cenário aprovado
    assert any("receita média do ente" in m for m in material["motivos_visto"])
    # M2.7: não há visto; a troca material é automática e o motivo fica na justificativa
    sem_visto = simulacao.aplicar_evidencia(_entrada_modelo2(forte), contexto)
    assert sem_visto["status"] == "AUTOMATICA" and sem_visto["valor_aprovado"] == 50_000_000
    assert "Troca material" in sem_visto["justificativa"]
    # diferença pequena só com SIOPE e SIOPS contra (1,25 < 2,0): prevalece a DCA
    fraca = simulacao.aplicar_evidencia(_entrada_modelo2({**base, "SIOPE": _v(92_000_000), "SIOPS": _v(92_500_000)}))
    assert fraca["regra"] == "E1D" and fraca["status"] == "AUTOMATICA" and fraca["valor_proposto"] == 100_000_000
    # diferença grande com evidência só moderada: revisão
    moderada = simulacao.aplicar_evidencia(_entrada_modelo2({**base, "SIOPE": _v(50_000_000), "SIOPS": _v(50_100_000),
                                                             "SICONFI_MSC": _v(100_000_000)}))
    assert moderada["regra"] == "E4" and moderada["status"] == "PENDENTE"


def test_modelo2_icms_estadual_exige_rreo_e_troca_exige_visto():
    iguais = {"SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SIOPE": _v(100_000_000), "SIOPS": _v(100_000_000)}
    sem_rreo = simulacao.aplicar_evidencia(_entrada_modelo2(iguais, esfera="ESTADO"))
    assert sem_rreo["status"] == "PENDENTE" and "exige também o RREO" in sem_rreo["justificativa"]
    com_rreo = simulacao.aplicar_evidencia(_entrada_modelo2({**iguais, "SICONFI_RREO": _v(100_000_000)}, esfera="ESTADO"))
    assert com_rreo["status"] == "AUTOMATICA"
    troca = simulacao.aplicar_evidencia(_entrada_modelo2({
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SIOPE": _v(70_000_000), "SIOPS": _v(70_000_000),
        "SICONFI_RREO": _v(70_000_000),
    }, esfera="ESTADO"), politica="M2.6")
    assert troca["regra"] == "E2D" and troca["status"] == "VISTO" and "Estado/DF" in troca["motivos_visto"]


def _serie_iss(valores_por_ano, outros_por_ano=None, id_ente=9900999, uf="BA", componente="ISS_MUN"):
    """Casos de um ente, um por exercício, para os validadores de série."""
    casos = []
    for indice, (ano, dca) in enumerate(sorted(valores_por_ano.items())):
        valores = {"SICONFI_DCA": _v(dca, "REFERENCIA"), **((outros_por_ano or {}).get(ano) or {})}
        caso = _entrada_modelo2(valores)
        caso.id, caso.id_ente, caso.uf, caso.exercicio, caso.componente = (
            id_ente * 10 + indice, id_ente, uf, ano, componente)
        casos.append(caso)
    return casos


def test_modelo2_v11_salto_sem_confirmacao():
    # ente de referência fixa o total nacional; o salto de 2023 é ~100× a participação habitual
    base = _serie_iss({2021: 10**10, 2022: 10**10, 2023: 10**10, 2024: 10**10}, id_ente=9900001)
    salto = _serie_iss({2021: 30_000_000, 2022: 31_000_000, 2023: 4_000_000_000, 2024: 32_000_000})
    validadores, _ = simulacao.calcular_validadores(base + salto)
    assert "V-11" in validadores[salto[2].id] and "erro provável" in validadores[salto[2].id]["V-11"]
    assert all(c.id not in validadores for c in salto if c.exercicio != 2023)
    # confirmado pelo SIOPE no mesmo valor: salto real, não sinaliza
    confirmado = _serie_iss({2021: 30_000_000, 2022: 31_000_000, 2023: 4_000_000_000, 2024: 32_000_000},
                            {2023: {"SIOPE": _v(4_000_000_000)}})
    validadores, _ = simulacao.calcular_validadores(base + confirmado)
    assert confirmado[2].id not in validadores
    # a V-11 trava a manutenção mesmo com confirmações de peso
    valores = {"SICONFI_DCA": _v(4_000_000_000, "REFERENCIA"), "TCE": _v(4_000_000_000), "SICONFI_RREO": _v(4_000_000_000),
               "SEFAZ": _v(4_000_000_000)}
    resultado = simulacao.aplicar_evidencia(_entrada_modelo2(valores), _contexto(validadores={1: {"V-11": "pico"}}))
    assert resultado["regra"] == "E1A" and resultado["status"] == "PENDENTE"


def test_modelo2_v05_repetido_entre_exercicios():
    casos = _serie_iss({2022: 532_677_206, 2023: 532_677_206, 2024: 600_000_000})
    validadores, _ = simulacao.calcular_validadores(casos)
    assert set(validadores) == {casos[0].id, casos[1].id} and "V-05" in validadores[casos[1].id]
    pequeno = _serie_iss({2022: 900_000, 2023: 900_000})  # abaixo de R$ 10 mil
    assert simulacao.calcular_validadores(pequeno)[0] == {}


def test_modelo2_v06_repetido_entre_municipios():
    a = _serie_iss({2023: 532_677_206}, id_ente=1200054, uf="AC")
    b = _serie_iss({2023: 532_677_206}, id_ente=1200252, uf="AC")
    outra_uf = _serie_iss({2023: 532_677_206}, id_ente=2900000, uf="BA")
    validadores, _ = simulacao.calcular_validadores(a + b + outra_uf)
    assert "V-06" in validadores[a[0].id] and "V-06" in validadores[b[0].id]
    assert outra_uf[0].id not in validadores  # só compara municípios da mesma UF
    # exceção: a Sefaz também informa o mesmo valor para os dois
    sa = _serie_iss({2023: 532_677_206}, {2023: {"SEFAZ": _v(532_677_206)}}, id_ente=1200054, uf="AC",
                    componente="COTA_ICMS_MUN")
    sb = _serie_iss({2023: 532_677_206}, {2023: {"SEFAZ": _v(532_677_206)}}, id_ente=1200252, uf="AC",
                    componente="COTA_ICMS_MUN")
    assert simulacao.calcular_validadores(sa + sb)[0] == {}


def _cota(valores):
    caso = _entrada_modelo2(valores)
    caso.componente = "COTA_ICMS_MUN"
    return caso


def test_modelo2_v09_fonte_externa_determinante_deixa_pendente():
    # DCA confirmada só pela Sefaz e pelo BB, que divergem entre si em mais de 5%? Não: aqui a Sefaz confirma e
    # diverge do BB; sem Sefaz e BB a DCA não teria evidência suficiente → pendente.
    determinante = simulacao.aplicar_evidencia(_cota({
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SEFAZ": _v(100_000_000), "BB": _v(80_000_000),
        "SICONFI_RREO": _v(100_000_000), "SICONFI_MSC": _v(100_000_000),
    }))
    assert determinante["status"] == "PENDENTE" and determinante["regra"].endswith("+V09")
    assert "V-09" in determinante["validadores"] and "determinante" in determinante["justificativa"]
    # com SIOPE e SIOPS também confirmando, a decisão automática se sustenta sem as fontes externas
    sustentada = simulacao.aplicar_evidencia(_cota({
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SEFAZ": _v(100_000_000), "BB": _v(80_000_000),
        "SIOPE": _v(100_000_000), "SIOPS": _v(100_000_000), "SICONFI_RREO": _v(100_000_000),
    }))
    assert sustentada["status"] == "AUTOMATICA" and "não é determinante" in sustentada["justificativa"]
    # sem divergência entre as externas (≤ 5%), nada muda
    sem_v09 = simulacao.aplicar_evidencia(_cota({
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SEFAZ": _v(100_000_000), "BB": _v(97_000_000),
        "SICONFI_RREO": _v(100_000_000), "SICONFI_MSC": _v(100_000_000),
    }))
    assert "V-09" not in sem_v09["validadores"]


def test_modelo2_rreo_desempata_perfil_d():
    resultado = simulacao.aplicar_evidencia(_entrada_modelo2({
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SIOPS": _v(100_000_000), "SICONFI_RREO": _v(100_000_000),
        "SICONFI_MSC": _v(100_000_000), "SIOPE": _v(70_000_000),
    }))
    assert resultado["regra"] == "E1B" and resultado["status"] == "AUTOMATICA"
    assert "unilateral para menos" in resultado["justificativa"]


def test_modelo2_diferenca_explicada_por_parcela():
    contexto = _contexto(parcelas={(9900999, 2023, "ISS_MUN", "SIOPE"): {"MULTAS_JUROS": 8_000_000, "DA_PRINCIPAL": 2_000_000}})
    resultado = simulacao.aplicar_evidencia(_entrada_modelo2({
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SIOPE": _v(110_000_000), "SIOPS": _v(100_000_000),
        "SICONFI_RREO": _v(100_000_000),
    }), contexto)
    assert resultado["status"] == "AUTOMATICA" and resultado["valor_proposto"] == 100_000_000
    assert "SIOPE multas e juros + SIOPE dívida ativa" in resultado["justificativa"]
    assert resultado["peso_dca"] > simulacao.peso_evidencia(["SIOPS", "SICONFI_RREO"])


def _cota(valores):
    caso = _entrada_modelo2(valores)
    caso.componente = "COTA_ICMS_MUN"
    return caso


def test_modelo2_dca_liquida_do_fundeb_vira_bruta():
    # P12 definida: a cota-parte entra bruta; DCA = 80% do bruto das demais fontes é trocada pelo bruto.
    resultado = simulacao.aplicar_evidencia(_cota({
        "SICONFI_DCA": _v(80_000_000, "REFERENCIA"), "SIOPE": _v(100_000_000), "SIOPS": _v(100_000_000),
        "TCE": _v(100_000_000),
    }), _contexto(), politica="M2.5")
    assert resultado["regra"] == "E2E" and resultado["status"] == "AUTOMATICA"
    assert resultado["valor_proposto"] == 100_000_000
    assert "líquida do FUNDEB" in resultado["justificativa"] and "R$ 800.000,00" in resultado["justificativa"]
    assert "p12" not in simulacao.FiltrosSimulador.de_query({"p12": "bruta"}).query()


def test_modelo2_fonte_liquida_do_fundeb_confirma_dca_bruta():
    # TCE e SIOPS informaram a cota já deduzida dos 20% do FUNDEB: confirmam a DCA bruta, não a contradizem.
    resultado = simulacao.aplicar_evidencia(_cota({
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SIOPE": _v(100_000_000), "SIOPS": _v(80_000_000),
        "TCE": _v(80_000_000),
    }), _contexto(), politica="M2.5")
    assert resultado["regra"] == "E1A" and resultado["status"] == "AUTOMATICA"
    assert resultado["valor_proposto"] == 100_000_000 and resultado["peso_dca"] == 2.25
    assert set(resultado["fontes_liquidas_fundeb"]) == {"SIOPS", "TCE"}
    assert "TCE informou R$ 800.000,00, 80% de R$ 1.000.000,00" in resultado["justificativa"]
    # M2.5: consenso de valores líquidos não derruba uma DCA bruta (antes virava troca E2D)
    contra = simulacao.aplicar_evidencia(_cota({
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SIOPE": _v(80_000_000), "SIOPS": _v(80_000_000),
        "TCE": _v(80_000_000),
    }), _contexto(), politica="M2.5")
    assert contra["regra"] == "E1A" and contra["valor_proposto"] == 100_000_000
    # M2.6 (R3): o tribunal e mais uma fonte, sem nenhuma externa a favor da DCA, trocam-na pelo valor declarado
    # (validado em Várzea Nova 2025: Sefaz e BB a 80% da DCA indicavam o valor certo)
    contra = simulacao.aplicar_evidencia(_cota({
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SIOPE": _v(80_000_000), "SIOPS": _v(80_000_000),
        "TCE": _v(80_000_000),
    }), _contexto())
    assert contra["regra"] == "E2X" and contra["valor_proposto"] == 80_000_000
    # sem DCA: a fonte líquida é reconhecida contra as demais e o valor adotado é o bruto
    sem_dca = simulacao.aplicar_evidencia(_cota({
        "SICONFI_DCA": {"original": None, "estado": "AUSENTE"}, "SIOPE": _v(100_000_000), "SIOPS": _v(100_000_000), "TCE": _v(80_000_000),
    }), _contexto())
    assert sem_dca["regra"] == "E2B" and sem_dca["valor_proposto"] == 100_000_000
    assert sem_dca["peso_alternativa"] == 2.25 and sem_dca["fontes_liquidas_fundeb"] == ["TCE"]
    # fora da cota-parte não há conversão
    iss = simulacao.aplicar_evidencia(_entrada_modelo2({
        "SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SIOPE": _v(80_000_000), "SIOPS": _v(80_000_000),
        "TCE": _v(80_000_000),
    }), _contexto())
    assert iss["regra"] == "E2D" and iss["fontes_liquidas_fundeb"] == []


def test_modelo2_imaterialidade_e_piso_de_concordancia():
    divergente = {"SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SIOPE": _v(60_000_000)}
    sem_contexto = simulacao.aplicar_evidencia(_entrada_modelo2(divergente))
    assert sem_contexto["status"] == "PENDENTE"
    grande = _contexto(receita_media_ente={9900999: 10**13}, anos_componente={"ISS_MUN": 7}, total_nacional=10**15)
    imaterial = simulacao.aplicar_evidencia(_entrada_modelo2(divergente), grande)
    assert imaterial["regra"] == "E1C" and imaterial["status"] == "AUTOMATICA"
    # M2.5: concordância só relativa, até 0,1%, sem piso em reais; dois zeros concordam
    assert simulacao._concorda(100_000_000, 100_100_000) and not simulacao._concorda(100_000_000, 100_110_000)
    assert not simulacao._concorda(2_000, 2_100) and simulacao._concorda(0, 0) and not simulacao._concorda(0, 1)


def test_modelo2_conservacao_da_uf_reforca_a_troca():
    def caso_cota(contexto):
        caso = _entrada_modelo2({
            "SICONFI_DCA": _v(150_000_000_00, "REFERENCIA"), "SIOPE": _v(100_000_000_00), "SIOPS": _v(100_000_000_00),
        })
        caso.componente = "COTA_ICMS_MUN"
        return simulacao.aplicar_evidencia(caso, contexto)
    sem = caso_cota(_contexto())
    assert sem["status"] == "PENDENTE"  # SIOPE + SIOPS (1,25) não bastam contra uma DCA isolada (1,75)
    uf_inflada = _contexto(conservacao={("BA", 2023): {"repasse": 1_000_000_000_00, "soma": 1_050_000_000_00}})
    com = caso_cota(uf_inflada)
    assert com["regra"] == "E2D" and com["valor_proposto"] == 100_000_000_00
    assert "repasse declarado pelo Estado" in com["justificativa"] and com["peso_alternativa"] == 1.75


def test_interface_simulador_e_exportacao(demo):
    destino, _ = demo
    with TestClient(criar_app(destino)) as cliente:
        _entrar(cliente, destino, "Simulador", "ANALISTA", "/simulador")
        pagina = cliente.get("/simulador?diferenca=").text
        assert "Simulador comparativo de metodologias" in pagina
        assert "Modelo 1 · Degraus" in pagina and "Modelo 2 · Evidência e impacto" in pagina
        assert "Fictício B" in pagina and "não registra nem altera decisões" in pagina
        resposta = cliente.get("/simulador/exportar?diferenca=")
        assert resposta.status_code == 200
        assert resposta.headers["content-type"].startswith("text/csv")
        texto = resposta.content.decode("utf-8-sig")
        assert texto.splitlines()[0].startswith("execucao;codigo_ente") and "9900102" in texto
        assert "Exportar consulta em Excel" in pagina
        assert "Modelo 3 · Funil de validação externa" in pagina and "casos resolvidos em cada etapa do funil" in pagina
        resposta = cliente.get("/simulador/exportar?diferenca=&formato=xlsx")
        assert resposta.status_code == 200
        assert resposta.headers["content-type"].startswith("application/vnd.openxmlformats")
        assert resposta.headers["content-disposition"].endswith('.xlsx"')
        from openpyxl import load_workbook
        livro = load_workbook(io.BytesIO(resposta.content), read_only=True)
        assert livro.sheetnames == ["Casos", "Resumo"]
        linhas = list(livro["Casos"].iter_rows(values_only=True))
        assert linhas[0][:3] == ("Execução", "Código IBGE", "Ente")
        assert "M3 · regra" in linhas[0] and "Diferença M3 − M2 aprovado (R$)" in linhas[0]
        regras_m3 = {l[linhas[0].index("M3 · regra")] for l in linhas[1:]}
        assert regras_m3 <= {"F1A", "F1B", "F2A", "F2B", "F3A", "F3B", "F4", "FP", "UNIVERSO"} and regras_m3
        assert any(linha[1] == 9900102 for linha in linhas[1:])
        coluna_valor = linhas[0].index("Valor original (R$)")
        csv_linhas = [l.split(";") for l in texto.splitlines()[1:]]
        assert all(re.fullmatch(r"-?\d+,\d{2}", l[8]) for l in csv_linhas if l[8])  # reais, vírgula decimal
        centavos = sorted(round(float(l[8].replace(",", ".")) * 100) for l in csv_linhas if l[8])
        reais = sorted(round(l[coluna_valor] * 100) for l in linhas[1:] if l[coluna_valor] is not None)
        assert centavos == reais  # mesmos valores, em reais no Excel
        resumo = {l[0]: l[1] for l in livro["Resumo"].iter_rows(values_only=True) if l and l[0]}
        assert resumo["Cota-parte do ICMS"].startswith("cota-parte bruta") and resumo["Casos exportados"] == len(linhas) - 1


def test_filtro_simulador_preserva_toda_a_base():
    assert simulacao.FiltrosSimulador.de_query({}).diferenca == "modelos"
    assert simulacao.FiltrosSimulador.de_query({"diferenca": ""}).diferenca == ""


def test_importacao_pela_tela_com_previa_e_erros(demo):
    destino, _ = demo
    conteudo = "codigo;exercicio;valor declarado\n9900107;2024;1.234.567,89\n1234567;2024;10\n9900108;2024;abc\n9900108;2024;5\n".encode("utf-8")
    with TestClient(criar_app(destino)) as cliente:
        _entrar(cliente, destino, "Importador", "ANALISTA", "/")
        tela = cliente.post("/importar/arquivo", files={"arquivo": ("balanco_teste.csv", conteudo, "text/csv")}).text
        token = re.search(r'name="token" value="([0-9a-f]+)"', tela).group(1)
        assert "valor declarado" in tela
        resposta = cliente.post("/importar/mapear", data={
            "token": token, "aba": "CSV", "linha_cabecalho": "1", "acao": "confirmar", "declaracao": "BALANCO",
            "componente": "ISS_MUN", "coluna_ente": "codigo", "coluna_exercicio": "exercicio",
            "valor_coluna_1": "valor declarado", "valor_campo_1": "ISS_TOTAL", "valor_parcela_1": "TOTAL", "valor_conceito_1": "LIQUIDO",
        }).text
        assert "Importação concluída" in resposta
        assert "Código do ente não encontrado" in resposta
        assert "Formato numérico inválido" in resposta
        assert "Duplicado no arquivo" in resposta
    conexao = sqlite3.connect(destino)
    estados = dict(conexao.execute("select estado, count(*) from cf_registro where declaracao_id='BALANCO' group by estado").fetchall())
    assert estados.get("VALOR", 0) >= 2 and estados.get("INVALIDO") == 1
    valor = conexao.execute("select valor_centavos from cf_registro where declaracao_id='BALANCO' and id_ente=9900107").fetchone()[0]
    assert valor == 123456789


def test_migracao_preserva_versao_1(tmp_path):
    from datetime import datetime

    from validacao.conferencia.migracao import migrar
    from validacao.db import criar_tabelas
    from validacao.modelos import Carga, Decisao, Ente, Usuario, ValorObservado
    from validacao.catalogo import semear

    destino = tmp_path / "v1.sqlite"
    engine = criar_engine(destino)
    criar_tabelas(engine)
    with Session(engine) as session:
        semear(session)
        session.add(Ente(id_ente=2927408, esfera="MUNICIPIO", uf="BA", nome="Prefeitura Municipal de Salvador - BA", capital=True, tribunal_competente="TCM-BA"))
        session.add(Usuario(id=1, nome="Ana", perfil="ANALISTA"))
        session.add(Carga(id=1, fonte_id="SICONFI", arquivo_ou_endpoint="C:\\pasta\\SICONFI_DCA.xlsx", hash="h1",
                          data_extracao=datetime(2026, 10, 14), data_carga=datetime(2026, 10, 29), exercicios="2024",
                          usuario="carga_local", situacao="CONCLUIDA"))
        session.flush()
        session.add(ValorObservado(carga_id=1, id_ente=2927408, ano=2024, componente_id="ISS_TOTAL", valor=1979102342.31, conta_origem="ISS", linha_origem=10))
        session.add(Decisao(id_ente=2927408, ano=2024, bloco="ISS", acao="USAR_SUGERIDA", fonte="SICONFI", valor=1979102342.31,
                            usuario_id=1, data=datetime(2026, 10, 29, 15, 51), cargas_usadas='{"SICONFI": 1}', estado="VIGENTE"))
        session.commit()
    resumo = migrar(engine)
    assert {k: resumo[k] for k in ("lotes", "registros", "decisoes")} == {"lotes": 1, "registros": 1, "decisoes": 1}
    segundo = migrar(engine)  # idempotente
    assert {k: segundo[k] for k in ("lotes", "registros", "decisoes")} == {"lotes": 0, "registros": 0, "decisoes": 0}
    assert segundo["atualizacao"]["registros_copiados"] == 0
    executar(engine, "teste")
    with Session(engine) as session:
        registro = session.scalar(select(cf.Registro))
        assert registro.valor_centavos == 197910234231
        assert json.loads(registro.procedencia)["linha"] == 10
        decisao = session.scalar(select(cf.DecisaoCaso))
        assert decisao.origem == "MIGRADA_V1" and decisao.decisao_legada_id == 1 and decisao.usuario == "Ana"
        assert decisao.impressao != ""  # registrada na primeira validação
        caso = caso_por_chave(session, 2927408, 2024, "ISS_MUN")
        assert caso.nome_ente == "Salvador"
        assert situacao_do_caso(caso, decisao) == "ESCLARECIDO"
        assert session.scalar(select(func.count()).select_from(ValorObservado)) == 1


# ------------------------------------------- componentes e pacote SICONFI

def test_pacote_siconfi_rreo_msc_e_consultas(demo):
    destino, relatorio = demo
    pacote = relatorio["pacote"]
    assert pacote["SICONFI_RREO"]["novos"] > 0 and pacote["SICONFI_MSC"]["novos"] > 0
    assert pacote["status"] > 0
    session, caso = _caso(destino, 9900101, 2022)
    assert "|DSI|" in caso.tipos  # RREO 8% acima da DCA
    valores = expandir_valores(caso.valores)
    assert valores["SICONFI_RREO"]["comparabilidade"] == "SIM"
    falha = session.scalar(select(cf.Consulta).where(cf.Consulta.id_ente == 9900103, cf.Consulta.ano == 2023, cf.Consulta.fonte == "MSC"))
    assert falha is not None and falha.ok is False
    # reimportar o mesmo pacote não duplica
    from validacao.conferencia.pacote_siconfi import importar_pacote

    antes = session.scalar(select(func.count()).select_from(cf.Registro))
    session.close()
    segundo = importar_pacote(criar_engine(destino), Path(destino).parent / "pacote_siconfi_ficticio", "teste")
    assert segundo["SICONFI_RREO"]["situacao"] == "JA_IMPORTADO"
    with Session(criar_engine(destino)) as s2:
        assert s2.scalar(select(func.count()).select_from(cf.Registro)) == antes


def test_inferencia_fundeb_na_cota():
    dca = montar_fonte("SICONFI_DCA", [
        RegistroV(1, "SICONFI_DCA", "COTA_RECEBIDA_TOTAL", "TOTAL", "LIQUIDO", 1_000_000, "VALOR"),
        RegistroV(2, "SICONFI_DCA", "COTA_RECEBIDA_FUNDEB", "FUNDEB", "INFORMATIVO", 200_000, "VALOR"),
    ])
    tce = montar_fonte("TCE", [RegistroV(3, "TCE", "COTA_RECEBIDA_TOTAL", "TOTAL", "BRUTO", 800_000, "VALOR")])
    siope = montar_fonte("SIOPE", [RegistroV(4, "SIOPE", "COTA_RECEBIDA_TOTAL", "TOTAL", "LIQUIDO", 800_000, "VALOR")])
    comp = comparar(dca, siope, "LIQUIDO")
    assert comp.situacao == "RESSALVA" and comp.inferencia == "FUNDEB" and comp.absoluta == 0
    assert "FUNDEB" in comp.motivo
    assert comparar(dca, tce, "LIQUIDO").situacao == "NAO"  # bruto sem deduções: não comparável


def test_conciliacao_cota_na_uf():
    from validacao.conferencia.regras import Contexto, avaliar

    icms = montar_fonte("SICONFI_DCA", [
        RegistroV(1, "SICONFI_DCA", "ICMS_TOTAL", "TOTAL", "LIQUIDO", 4_000_000_00, "VALOR"),
        RegistroV(2, "SICONFI_DCA", "COTA_REPASSADA", "COTA_REPASSADA", "INFORMATIVO", 12_000_00, "VALOR"),
    ])
    ctx = Contexto(id_ente=13, nome_ente="Amazonas", uf="AM", exercicio=2023, exigivel=True, motivo_exigibilidade="",
                   principal="SICONFI_DCA", precedencia=["SICONFI_DCA"], conceito_ref="LIQUIDO",
                   fontes={"SICONFI_DCA": icms}, comparacoes={}, grupos={"SICONFI_DCA": "SICONFI"}, series={},
                   repeticoes_entes={}, componente="ICMS_UF", extras={"cota_municipal_uf": 1_000_000_00, "municipios_uf": 62})
    alertas = [a for a in avaliar(ctx, {}) if a.regra == "UFC"]
    assert len(alertas) == 1 and "62 municípios" in alertas[0].mensagem and "0,3%" in alertas[0].mensagem


def test_df_vira_componentes_proprios(tmp_path):
    from datetime import datetime

    from validacao.catalogo import semear
    from validacao.conferencia.migracao import migrar
    from validacao.db import criar_tabelas
    from validacao.modelos import Carga, Ente, ValorObservado

    engine = criar_engine(tmp_path / "df.sqlite")
    criar_tabelas(engine)
    with Session(engine) as session:
        semear(session)
        session.add(Ente(id_ente=53, esfera="DF", uf="DF", nome="Governo do Distrito Federal", capital=False, tribunal_competente="TCDF"))
        session.add(Carga(id=1, fonte_id="SICONFI", arquivo_ou_endpoint="dca.xlsx", hash="h", data_extracao=datetime(2026, 10, 1),
                          data_carga=datetime(2026, 10, 1), exercicios="2024", usuario="x", situacao="CONCLUIDA"))
        session.flush()
        session.add(ValorObservado(carga_id=1, id_ente=53, ano=2024, componente_id="ISS_TOTAL", valor=10.0))
        session.add(ValorObservado(carga_id=1, id_ente=53, ano=2024, componente_id="ICMS_TOTAL", valor=20.0))
        session.commit()
    migrar(engine)
    executar(engine, "teste")
    with Session(engine) as session:
        componentes = set(session.scalars(select(cf.Registro.componente_id)))
        assert componentes == {"ISS_DF", "ICMS_DF"}
        caso = caso_por_chave(session, 53, 2024, "ICMS_DF")
        assert caso is not None and caso.valor_principal == 2000 and caso.nome_ente == "Distrito Federal"


def test_paineis_visao_e_recuperacao(demo):
    destino, _ = demo
    with TestClient(criar_app(destino)) as cliente:
        _entrar(cliente, destino, "Gestor", "ANALISTA", "/visao")
        visao = cliente.get("/visao").text
        assert "Visão geral da base de referência" in visao and "Cota-parte do ICMS" in visao
        assert "Concordância das fontes" in visao
        rec = cliente.get("/recuperacao?componente=ISS_MUN&filtro=falha_consulta").text
        assert "Fictício C" in rec and "Fictício A" not in rec
        assert "Consulta com erro" in rec


def test_dados_dos_alertas_no_painel_do_caso(demo):
    from validacao.conferencia.evidencia import GERADORES, dados_alertas
    from validacao.conferencia.consultas import detalhe

    destino, _ = demo
    engine = criar_engine(destino)
    with Session(engine) as session:
        execucao = session.scalar(select(func.max(cf.Execucao.id)))
        alertas = list(session.scalars(select(cf.Alerta).where(cf.Alerta.execucao_id == execucao)))
        regras = set()
        for alerta in alertas:
            if alerta.regra not in GERADORES:
                continue
            caso = session.get(cf.Caso, alerta.caso_id)
            tabela = dados_alertas(session, caso, detalhe(session, caso))[alerta.id]
            assert "Não foi possível" not in (tabela["nota"] or ""), (alerta.regra, tabela["nota"])
            regras.add(alerta.regra)
        assert {"DSI", "AUS", "VAR"} <= regras
        caso_id = next(a.caso_id for a in alertas if a.regra == "DSI")
    with TestClient(criar_app(destino)) as cliente:
        _entrar(cliente, destino, "Analista", "ANALISTA", "/")
        painel = cliente.get(f"/caso/{caso_id}?parcial=1").text
        assert "Ver os dados que geraram o alerta" in painel and "Valor usado na comparação" in painel


def test_dados_da_repeticao_entre_entes_e_exercicios(tmp_path):
    """Dois entes com o mesmo valor em dois exercícios: a tela lista o outro ente e os exercícios coincidentes."""
    from validacao.conferencia.evidencia import dados_alertas
    from validacao.conferencia.consultas import detalhe

    destino = tmp_path / "rep.sqlite"
    construir(destino)
    engine = criar_engine(destino)
    with Session(engine) as session:
        entes = [e for e, in session.execute(select(cf.Registro.id_ente).where(cf.Registro.componente_id == "ISS_MUN").distinct().limit(2))]
    conteudo = ("COD_IBGE;ANO;ISS\n" + "".join(f"{e};{a};777777,77\n" for e in entes for a in (2021, 2022))).encode()
    with Session(engine) as session:
        importar_demo(session, "SICONFI_DCA", conteudo, "repeticao.csv")
        session.commit()
    executar(engine, "teste", componente="ISS_MUN")
    with Session(engine) as session:
        caso = caso_por_chave(session, entes[0], 2022, "ISS_MUN")
        info = detalhe(session, caso)
        dados = dados_alertas(session, caso, info)
        por_regra = {a.regra: dados[a.id] for a in info["alertas"] if a.id in dados}
        assert "REE" in por_regra and "REP" in por_regra
        ree = por_regra["REE"]["linhas"]
        assert str(entes[1]) in [l["celulas"][2] for l in ree]
        outro = next(l for l in ree if l["celulas"][2] == str(entes[1]))
        assert outro["celulas"][4] == "2021" and outro["caso"]
        rep = [l["celulas"][0] for l in por_regra["REP"]["linhas"] if l["destaque"]]
        assert rep == ["2021", "2022"]


def test_tela_de_importacao_mostra_etapas_conferencia_e_filtro(demo):
    destino, relatorio = demo
    diagnostico = relatorio["pacote"]["diagnostico"]
    textos = " ".join(t for _n, t in diagnostico["observacoes"])
    assert "conferem, linha a linha" in textos and "confere com valor_msc" in textos
    assert any("falharam" in t for t in [t for _n, t in diagnostico["observacoes"]])  # ente C, MSC 2023
    with TestClient(criar_app(destino)) as cliente:
        _entrar(cliente, destino, "Analista", "ANALISTA", "/")
        pagina = cliente.get("/importar").text
        assert "O que entrou no sistema" in pagina and "Conferência dos arquivos" in pagina
        assert "Importado e validado" in pagina
        # o link de divergências leva à central só com casos em que a fonte está no alerta DSI
        central = cliente.get("/?enviado=1&componente=ISS_MUN&tipo=DSI&fonte=SICONFI_RREO").text
        assert "Fictício A" in central
        vazio = cliente.get("/?enviado=1&componente=ISS_MUN&tipo=DSI&fonte=SIOPS").text
        assert "Fictício A" not in vazio


def test_central_mostra_coluna_dca_antes_do_rreo(demo):
    destino, _ = demo
    with TestClient(criar_app(destino)) as cliente:
        _entrar(cliente, destino, "Analista", "ANALISTA", "/")
        html = cliente.get("/").text
        cabecalhos = re.findall(r'<th class="num"[^>]*>([^<]+)</th>', html)
        assert cabecalhos[:4] == ["Principal", "DCA", "RREO", "MSC"]
        assert 'class="fonte ref-col"' in html  # a DCA de referência mostra o valor, não só "referência"


def _v(original, comp="SIM", assinada=0, pct=0.0, estado="VALOR", alertas=()):
    return {"original": original, "normalizado": original, "estado": estado, "comparabilidade": comp,
            "assinada": assinada, "percentual": pct, "alertas": list(alertas)}


def test_escala_de_confianca():
    from validacao.conferencia.confianca import classificar

    ref = {"SICONFI_DCA": _v(1_000_000_00, "REFERENCIA", None, None)}
    def caso(**fontes):
        return {**ref, **fontes}
    iguais = dict(SIOPE=_v(1_000_000_00), SIOPS=_v(1_000_000_00), TCE=_v(1_000_000_00))
    assert classificar("ISS_MUN", "SICONFI_DCA", caso(**iguais), "EXIGIVEL", "CONFERIDO")[0] == 5
    # terceira independente diverge -> 4
    div = dict(iguais, TCE=_v(1_300_000_00, assinada=300_000_00, pct=0.3))
    assert classificar("ISS_MUN", "SICONFI_DCA", caso(**div), "EXIGIVEL", "ALERTA")[0] == 4
    # repetição sobre a DCA rebaixa para 4
    rep = {"SICONFI_DCA": _v(1_000_000_00, "REFERENCIA", None, None, alertas=["REP"]), **iguais}
    assert classificar("ISS_MUN", "SICONFI_DCA", rep, "EXIGIVEL", "ALERTA")[0] == 4
    # ICMS estadual limitado a 4
    nivel, motivo = classificar("ICMS_UF", "SICONFI_DCA", caso(**iguais), "EXIGIVEL", "CONFERIDO")
    assert nivel == 4 and "Limitado" in motivo
    # uma independente, nenhuma diverge -> 3; uma concorda e outra diverge -> 2
    assert classificar("ISS_MUN", "SICONFI_DCA", caso(SIOPE=_v(1_000_000_00)), "EXIGIVEL", "CONFERIDO")[0] == 3
    um_div = caso(SIOPE=_v(1_000_000_00), SIOPS=_v(1_500_000_00, assinada=500_000_00, pct=0.5))
    assert classificar("ISS_MUN", "SICONFI_DCA", um_div, "EXIGIVEL", "ALERTA")[0] == 2
    # padrão FUNDEB na cota: independentes = DCA / 0,8 -> 3
    fundeb = caso(SIOPE=_v(1_250_000_00, assinada=250_000_00, pct=0.25), SIOPS=_v(1_250_000_00, assinada=250_000_00, pct=0.25))
    nivel, motivo = classificar("COTA_ICMS_MUN", "SICONFI_DCA", fundeb, "EXIGIVEL", "ALERTA")
    assert nivel == 3 and "FUNDEB" in motivo
    # no ISS o mesmo padrão é DCA divergente com consenso -> 1
    assert classificar("ISS_MUN", "SICONFI_DCA", fundeb, "EXIGIVEL", "ALERTA")[0] == 1
    # DCA zero com independentes de acordo -> 1; sem consenso -> 0
    zero = {"SICONFI_DCA": _v(0, "REFERENCIA", None, None, estado="ZERO"),
            "SIOPE": _v(500_000_00, assinada=500_000_00, pct=None), "SIOPS": _v(500_000_00, assinada=500_000_00, pct=None)}
    nivel, motivo = classificar("ISS_MUN", "SICONFI_DCA", zero, "EXIGIVEL", "ALERTA")
    assert nivel == 1 and motivo.startswith("DCA declara zero")
    zero["SIOPS"] = _v(900_000_00, assinada=900_000_00, pct=None)
    assert classificar("ISS_MUN", "SICONFI_DCA", zero, "EXIGIVEL", "ALERTA")[0] == 0
    # sem DCA: RREO confirmado -> 3; sem DCA e RREO com consenso -> 2; nada -> 0
    rreo = {"SICONFI_RREO": _v(1_000_000_00, "REFERENCIA", None, None), "SIOPS": _v(1_000_000_00)}
    assert classificar("ISS_MUN", "SICONFI_RREO", rreo, "EXIGIVEL", "SEM_VALIDACAO")[0] == 3
    so_ind = {"SIOPE": _v(1_000_000_00, "SEM_REFERENCIA", None, None), "SIOPS": _v(1_000_500_00, "SEM_REFERENCIA", None, None)}
    assert classificar("ISS_MUN", None, so_ind, "EXIGIVEL", "ALERTA")[0] == 2
    assert classificar("ISS_MUN", None, {}, "EXIGIVEL", "ALERTA")[0] == 0
    # não exigível e fora do universo -> não avaliado
    assert classificar("ISS_MUN", None, {}, "NAO_EXIGIVEL", "NAO_EXIGIVEL")[0] is None
    assert classificar("ISS_MUN", "SICONFI_DCA", caso(**iguais), "EXIGIVEL", "EXCLUIDO")[0] is None


def test_coluna_analise_na_central_e_atualizacao_de_banco_antigo(demo, tmp_path):
    import shutil
    from validacao.conferencia.migracao import atualizar_estrutura

    destino, _ = demo
    with TestClient(criar_app(destino)) as cliente:
        _entrar(cliente, destino, "Analista", "ANALISTA", "/")
        html = cliente.get("/?enviado=1&somente_alerta=").text
        assert ">Análise</th>" in html and 'class="confianca c' in html
        baixos = cliente.get("/?enviado=1&somente_alerta=&confianca=ate2&ordem=confianca").text
        assert 'class="confianca c5"' not in baixos
    # banco anterior (sem as colunas): a atualização cria e preenche sem revalidar
    from validacao.db import copiar_sqlite

    copia = tmp_path / "antigo.sqlite"
    copiar_sqlite(destino, copia)  # com WAL, copiar só o arquivo .sqlite perderia o que está no -wal
    with sqlite3.connect(copia) as conexao:
        conexao.execute("ALTER TABLE cf_caso DROP COLUMN confianca")
        conexao.execute("ALTER TABLE cf_caso DROP COLUMN confianca_motivo")
        conexao.execute("UPDATE cf_configuracao SET valor = '\"2\"' WHERE chave = 'versao_esquema'")
    resumo = atualizar_estrutura(criar_engine(copia))
    assert resumo["casos_com_confianca"] > 0
    with sqlite3.connect(copia) as conexao:
        sem = conexao.execute("SELECT count(*) FROM cf_caso WHERE confianca IS NULL AND situacao_exercicio = 'EXIGIVEL' AND diagnostico != 'EXCLUIDO'").fetchone()[0]
        assert sem == 0


def test_coluna_dca_continua_apos_aplicar_filtros(demo):
    destino, _ = demo
    with TestClient(criar_app(destino)) as cliente:
        _entrar(cliente, destino, "Analista", "ANALISTA", "/")
        html = cliente.get("/").text
        assert 'name="col" value="SICONFI_DCA" checked' in html


def test_composicao_do_valor_por_fonte():
    from types import SimpleNamespace as N
    from validacao.conferencia.composicao import composicao_fonte

    def reg(i, campo, parcela, conceito, valor):
        return (N(id=i, declaracao_id="SICONFI_DCA", campo=campo, parcela=parcela, conceito=conceito, valor_centavos=valor,
                  estado="VALOR", periodo="ANUAL", versao=1, vigente=True, duplicado=None, lote_id=1, data_extracao=None,
                  procedencia='{"arquivo": "dca.xlsx", "linha": 7}'), N(id=1, arquivo="dca.xlsx"))
    info = {"registros": [
        reg(1, "ISS_TOTAL", "TOTAL", "LIQUIDO", 900_00), reg(2, "ISS_BRUTO", "BRUTO", "BRUTO", 1_000_00),
        reg(3, "ISS_OUTRAS_DEDUCOES", "OUTRAS_DEDUCOES", "DEDUCAO", -100_00), reg(4, "ISS_FUNDEB", "FUNDEB", "INFORMATIVO", 180_00),
    ], "valores": {"SICONFI_DCA": {"normalizado": 900_00, "comparabilidade": "REFERENCIA"}}}
    k = composicao_fonte(info, "SICONFI_DCA")
    assert [l["sinal"] for l in k["linhas"]] == ["+", "−"]
    assert k["conta"][-1]["valor"] == 900_00 and "confere" in k["conferencia"]
    assert k["liquido_fundeb_calculado"] == 720_00
    assert {m["valor"] for m in k["medidas"]} >= {900_00, 1_000_00, 720_00}


def test_autocompletar_de_entes(demo):
    destino, _ = demo
    with TestClient(criar_app(destino)) as cliente:
        _entrar(cliente, destino, "Analista", "ANALISTA", "/")
        por_nome = cliente.get("/api/entes?q=ficticio a").json()
        assert por_nome and por_nome[0]["id"] == 9900101  # sem acento e sem diferença de maiúsculas
        por_codigo = cliente.get("/api/entes?q=990010").json()
        assert {i["id"] for i in por_codigo} >= {9900101, 9900102}
        assert cliente.get("/api/entes?q=").json() == []
        assert "data-autocompletar-ente" in cliente.get("/").text


def _esperar_tarefa(banco, tarefa_id, limite=180):
    import time as _t

    from validacao.conferencia import tarefas

    inicio = _t.time()
    while _t.time() - inicio < limite:
        estado = tarefas.estado(banco, tarefa_id)
        if estado and not estado.get("rodando"):
            return estado
        _t.sleep(0.3)
    raise AssertionError(f"tarefa {tarefa_id} não terminou")


def test_tarefas_em_processo_separado(demo, tmp_path):
    """Validação e exportação rodam fora do servidor; a tela só acompanha o andamento."""
    from validacao.db import copiar_sqlite

    destino, _ = demo
    banco = tmp_path / "tarefas.sqlite"
    copiar_sqlite(destino, banco)
    with TestClient(criar_app(banco)) as cliente:
        _entrar(cliente, destino, "Analista", "ANALISTA", "/")
        antes = Session(criar_engine(banco)).scalar(select(func.max(cf.Execucao.id)))
        resposta = cliente.post("/validar").json()
        assert resposta["ok"]
        assert cliente.post("/validar").status_code == 409  # uma escrita por vez
        estado = _esperar_tarefa(banco, resposta["tarefa"])
        assert not estado["erro"], estado
        assert estado["execucao"] > antes
        assert cliente.get("/validar/estado").json()["execucao"] == estado["execucao"]
        for formato in ("csv", "xlsx", "zip"):
            inicio = cliente.post("/resultado/exportar/iniciar", data={"formato": formato, "query": "enviado=1&somente_alerta="}).json()
            final = _esperar_tarefa(banco, inicio["tarefa"])
            assert not final["erro"], final
            arquivo = cliente.get(f"/tarefas/{inicio['tarefa']}/arquivo")
            assert arquivo.status_code == 200 and len(arquivo.content) > 200
            assert final["nome_arquivo"].endswith(formato)


def test_cache_dos_paineis_muda_com_decisao(demo, tmp_path):
    from validacao.db import copiar_sqlite

    destino, _ = demo
    banco = tmp_path / "cache.sqlite"
    copiar_sqlite(destino, banco)
    with TestClient(criar_app(banco)) as cliente:
        _entrar(cliente, destino, "Analista", "ANALISTA", "/")
        primeira = cliente.get("/visao").text
        assert cliente.get("/visao").text == primeira  # segunda visita vem do cache
        engine = criar_engine(banco)
        with Session(engine) as session:
            caso = session.scalar(select(cf.Caso).where(cf.Caso.diagnostico == "ALERTA").order_by(cf.Caso.id.desc()))
            caso_id = caso.id
        r = cliente.post(f"/caso/{caso_id}/decidir", data={"acao": "MANTER_PRINCIPAL", "justificativa": "Conferido no balanço."})
        assert r.json()["ok"], r.text
        depois = cliente.get("/visao").text
        assert depois != primeira  # a decisão muda a versão dos dados e o painel é recalculado


def test_busca_de_ente_sem_acento_e_dados_brutos(demo):
    destino, _ = demo
    with TestClient(criar_app(destino)) as cliente:
        _entrar(cliente, destino, "Analista", "ANALISTA", "/")
        assert "Fictício A" in cliente.get("/?enviado=1&somente_alerta=&q=ficticio a").text
        pagina = cliente.get("/dados?componente=ISS_MUN&q=ficticio").text
        assert "Fictício" in pagina
        assert cliente.get("/dados?componente=ISS_MUN&pagina=2").status_code == 200


def test_banco_copiado_para_pasta_local(tmp_path, monkeypatch):
    import validacao.db as db
    from validacao.db import copiar_sqlite

    legado = tmp_path / "onedrive" / "data"
    local = tmp_path / "local"
    construir(legado / "validacao.sqlite")
    monkeypatch.setattr(db, "PASTA_DADOS_LEGADO", legado)
    monkeypatch.setattr(db, "BANCO_LEGADO", legado / "validacao.sqlite")
    monkeypatch.setattr(db, "PASTA_DADOS", local)
    monkeypatch.setattr(db, "BANCO_PADRAO", local / "validacao.sqlite")
    (local).mkdir(parents=True, exist_ok=True)
    (local / "validacao.copiando").write_bytes(b"sobra de tentativa interrompida")
    novo = db.mover_para_pasta_local(progresso=lambda m: None)
    assert novo == local / "validacao.sqlite" and novo.exists()
    assert not (local / "validacao.copiando").exists()
    # nenhum arquivo do banco fica aberto (no Windows, arquivo aberto impede renomear: WinError 32)
    import os as _os
    abertos = {_os.path.realpath(f"/proc/self/fd/{fd}") for fd in _os.listdir("/proc/self/fd")} if _os.path.isdir("/proc/self/fd") else set()
    assert not any(str(local) in caminho for caminho in abertos), abertos  # (o legado fica aberto pelo construir do teste)
    assert (legado / "validacao.sqlite").exists()  # o original fica
    assert "banco movido" in " ".join(p.name for p in legado.iterdir())
    assert db.mover_para_pasta_local(progresso=lambda m: None) is None  # só uma vez
    with sqlite3.connect(novo) as conexao:
        assert conexao.execute("select count(*) from cf_caso").fetchone()[0] > 0
    assert db.em_pasta_sincronizada(tmp_path / "OneDrive - SEFAZ" / "x.sqlite")
    assert not db.em_pasta_sincronizada(local / "x.sqlite")


def test_controle_de_acesso(demo, monkeypatch):
    from validacao.conferencia import acesso as contas

    destino, _ = demo
    with TestClient(criar_app(destino)) as cliente:
        assert cliente.get("/saude").json() == {"ok": True}
        # sem login, nenhum dado: telas redirecionam e o estado das tarefas é recusado
        for rota in ("/", "/visao", "/dados", "/resultado", "/usuarios", "/api/entes?q=a"):
            assert cliente.get(rota, follow_redirects=False).status_code in (303, 307), rota
        assert cliente.get("/validar/estado").status_code == 401
        assert 'name="senha"' in cliente.get("/login").text
        assert cliente.post("/login", data={"login": "nao.existe", "senha": "x"}).status_code == 401
        # a conta admin nasce com a senha inicial (hash no código) e só o administrador vê Usuários
        with Session(criar_engine(destino)) as session:
            admin = session.scalar(select(cf.Acesso).where(cf.Acesso.login == "admin"))
            assert admin is not None and admin.senha_hash == contas.HASH_ADMIN_INICIAL
        _entrar(cliente, destino, "Analista", "ANALISTA", "/")
        assert cliente.get("/usuarios").status_code == 403
        assert "/usuarios" not in cliente.get("/visao").text
        cliente.post("/sair")
        _entrar(cliente, destino, "Chefe", "ADMINISTRADOR", "/")
        pagina = cliente.get("/usuarios").text
        assert "Contas de acesso" in pagina and "t.analista" in pagina and "admin" in pagina
        # senha fraca recusada; conta nova com troca obrigatória
        fraca = cliente.post("/usuarios", data={"login": "maria.souza", "nome": "Maria Souza", "perfil": "ANALISTA",
                                                 "senha": "curta", "trocar_senha": "1"})
        assert "pelo menos 12" in fraca.text
        provisoria = "Prov1s0ria!Forte"
        criada = cliente.post("/usuarios", data={"login": "Maria.Souza", "nome": "Maria Souza", "perfil": "REVISOR",
                                                  "senha": provisoria, "trocar_senha": "1"})
        assert "maria.souza" in criada.text and provisoria in criada.text
        assert provisoria not in cliente.get("/usuarios").text  # a senha aparece uma vez só
        with Session(criar_engine(destino)) as session:
            maria = session.scalar(select(cf.Acesso).where(cf.Acesso.login == "maria.souza"))
            assert provisoria not in maria.senha_hash and contas.conferir_senha(provisoria, maria.senha_hash)
            maria_id = maria.usuario_id
    with TestClient(criar_app(destino)) as maria:
        resposta = maria.post("/login", data={"login": "maria.souza", "senha": provisoria, "volta": "/visao"})
        assert resposta.url.path == "/minha-senha"
        assert maria.get("/visao", follow_redirects=False).headers["location"] == "/minha-senha"
        assert maria.post("/minha-senha", data={"atual": provisoria, "nova": "Outra#Senha2026x",
                                                "confirmacao": "Outra#Senha2026y"}).status_code == 400
        trocou = maria.post("/minha-senha", data={"atual": provisoria, "nova": "Outra#Senha2026x",
                                                  "confirmacao": "Outra#Senha2026x"})
        assert trocou.url.path == "/visao" and "Senha alterada" in trocou.text
        # desativada pelo administrador: a sessão aberta cai na hora
        with Session(criar_engine(destino)) as session:
            chefe = session.scalar(select(cf.Acesso).where(cf.Acesso.login == "t.chefe"))
            contas.alterar_conta(session, maria_id, chefe.usuario_id, ativo=False)
        assert maria.get("/visao", follow_redirects=False).status_code == 303
        recusa = maria.post("/login", data={"login": "maria.souza", "senha": "Outra#Senha2026x"})
        assert recusa.status_code == 401 and "desativada" in recusa.text
    # bloqueio após 5 tentativas
    with Session(criar_engine(destino)) as session:
        contas.alterar_conta(session, maria_id, 0, ativo=True)
    with TestClient(criar_app(destino)) as cliente:
        for _ in range(5):
            cliente.post("/login", data={"login": "maria.souza", "senha": "errada"})
        bloqueada = cliente.post("/login", data={"login": "maria.souza", "senha": "Outra#Senha2026x"})
        assert bloqueada.status_code == 401 and "bloqueada" in bloqueada.text
    # o último administrador não pode ser rebaixado nem desativado
    from validacao.modelos import Usuario

    with Session(criar_engine(destino)) as session:
        admins = [a for a in session.scalars(select(cf.Acesso)).all()
                  if session.get(Usuario, a.usuario_id).perfil == "ADMINISTRADOR"]
        for a in admins[1:]:
            contas.alterar_conta(session, a.usuario_id, 0, ativo=False)
        with pytest.raises(contas.AcessoRecusado):
            contas.alterar_conta(session, admins[0].usuario_id, 0, perfil="ANALISTA")
        with pytest.raises(contas.AcessoRecusado):
            contas.alterar_conta(session, admins[0].usuario_id, 0, ativo=False)
        for a in admins[1:]:
            contas.alterar_conta(session, a.usuario_id, 0, ativo=True)

def test_senhas():
    from validacao.conferencia import acesso as contas

    guardado = contas.gerar_hash("Abc-123-def-456")
    assert guardado.startswith("scrypt$") and "Abc-123" not in guardado
    assert contas.conferir_senha("Abc-123-def-456", guardado) and not contas.conferir_senha("Abc-123-def-457", guardado)
    assert contas.gerar_hash("Abc-123-def-456") != guardado  # sal aleatório
    assert contas.problema_da_senha("curta1!")
    assert contas.problema_da_senha("somenteminusculasaqui")
    assert contas.problema_da_senha("Maria-Souza-2026", nome="Maria Souza")
    assert contas.problema_da_senha("Xq7!mR2#vL9pK4wz") is None
    gerada = contas.gerar_senha()
    assert len(gerada) == 20 and contas.problema_da_senha(gerada) is None


# ------------------------------------------------------- bases de layout fixo

def _xlsx(abas: dict) -> bytes:
    from openpyxl import Workbook

    livro = Workbook()
    livro.remove(livro.active)
    for nome, linhas in abas.items():
        aba = livro.create_sheet(nome)
        for linha in linhas:
            aba.append(list(linha))
    saida = io.BytesIO()
    livro.save(saida)
    return saida.getvalue()


def _planilhas_fixas(iss_a=1_000_000.0):
    dca = _xlsx({
        "SICONFI": [("ANO", "COD_IBGE", "ENTE", "ESFERA", "ICMS", "COTA_EST", "ISS", "COTA_MUN", "COMPEN_FIN", "COTA_COMPEN_FIN"),
                    (2023, 29, "Governo do Estado da Bahia", "Estado", 50_000_000.0, 12_500_000.0, None, None, 0, 0),
                    (2023, 9900101, "Fictício A", "Município", None, None, iss_a, 2_000_000.0, 10.0, 0)],
        "SICONFI_BRUTO": [("ANO", "COD_IBGE", "ENTE", "ESFERA", "ISS_BRUTO", "ISS_DEDUCOES_OUTRAS"),
                          (2023, 9900101, "Fictício A", "Município", iss_a + 5_000.0, 5_000.0)],
    })
    siops = _xlsx({
        "Municipios": [("UF", "COD_IBGE", "ANO", "BASE", "ENTE", "ISS", "Cota-Parte", "Comp. Fin"),
                       ("XX", 9900101, 2023, "SIOPS", "Fictício A", iss_a, 2_000_000.0, 0)],
        "Estados": [("UF", "COD_IBGE", "ANO", "BASE", "ENTE", "ICMS", "Cota-Parte", "Comp. Fin"),
                    ("BA", 29, 2023, "SIOPS", "BA", 50_000_000.0, 12_500_000.0, 0)],
    })
    siope = _xlsx({
        "Municipios": [("UF", "COD_IBGE", "ANO", "BASE", "Cota-Parte", "ISS", "ISS Principal", "ISS Multas e Juros Mora",
                        "ISS DA - Principal", "ISS DA - Multas e Juros", "ISS FECOP", "Compensacoes"),
                       ("XX", "9900101", 2023, "SIOPE", 2_000_000.0, iss_a, iss_a - 1_000.0, 1_000.0, None, None, None, None),
                       ("XX", "999999", 2023, "SIOPE", 1.0, 1.0, None, None, None, None, None, None)],
        "Estados": [("UF", "COD_IBGE", "ANO", "BASE", "ICMS", "ICMS Principal", "ICMS Multas e Juros Mora", "ICMS DA - Principal",
                     "ICMS DA - Multas e Juros", "ICMS FECOP", "Compensacoes"),
                    ("BA", "29", 2023, "SIOPE", 50_000_000.0, 49_000_000.0, 1_000_000.0, None, None, None, None)],
    })
    cabecalho_tce = ("UF", "Tribunal", "Cód. IBGE", "Município", "Exercício", "Principal", "Multas e juros", "Dívida ativa",
                     "Multas e juros da dívida ativa", "Outros itens / total sem abertura", "Total publicado", "Dedução FUNDEB",
                     "Outras deduções", "ISS — valor de referência", "Natureza do valor ISS", "Bruto", "Dedução FUNDEB",
                     "Outras deduções", "Líquido", "Valor único (sem classificação)", "Cota-parte — valor de referência",
                     "Natureza do valor cota-parte", "Observações")
    tce = _xlsx({
        "Leia-me": [("Arrecadação municipal",), ("Exercícios",), ("SEFAZ · Dados extraídos em 28/10/2026 pelo script",)],
        "ISS": [("t",), ("s",), (None,), ("UF", "Tribunal", "Cód. IBGE", "Município", "Situação"),
                ("XX", "TCE-XX", 9900101, "Fictício A", "Completo")],
        "Base detalhada": [("t",), ("s",), (None,), ("Identificação",), cabecalho_tce,
                           ("XX", "TCE-XX", 9900101, "Fictício A", 2023, iss_a, None, None, None, None, iss_a, None, None,
                            iss_a, "Bruto publicado", 2_500_000.0, -500_000.0, None, 2_000_000.0, None, 2_500_000.0,
                            "Bruto publicado", None)],
    })
    return {"dca.xlsx": dca, "siops.xlsx": siops, "siope.xlsx": siope, "tce.xlsx": tce}


def test_bases_de_layout_fixo(tmp_path):
    from validacao.conferencia import bases_fixas

    destino = tmp_path / "bases.sqlite"
    construir(destino)
    engine = criar_engine(destino)
    planilhas = _planilhas_fixas()
    ordenados = bases_fixas.ordenar(list(planilhas.items())[::-1])
    assert [fonte for fonte, _n, _c in ordenados] == ["SICONFI", "SIOPS", "SIOPE", "TCE"]  # DCA primeiro
    with pytest.raises(bases_fixas.LayoutDesconhecido):
        bases_fixas.identificar("outra.xlsx", _xlsx({"Planilha1": [("a", "b")]}))
    resultados = {}
    for fonte, nome, conteudo in ordenados:
        with Session(engine) as session:
            resultados[fonte] = bases_fixas.importar_arquivo(session, nome, conteudo, "teste")
    assert all(r["situacao"] == "IMPORTADO" and r["novos"] > 0 for r in resultados.values())
    assert resultados["SIOPE"]["ocorrencias"] == 1  # código 999999 sem ente: vai para o relatório, não aborta
    with Session(engine) as session:
        def vigente(declaracao, campo, ente=9900101):
            return session.scalar(select(cf.Registro).where(
                cf.Registro.declaracao_id == declaracao, cf.Registro.campo == campo, cf.Registro.id_ente == ente,
                cf.Registro.exercicio == 2023, cf.Registro.vigente.is_(True)))

        iss = vigente("SICONFI_DCA", "ISS_TOTAL")
        assert (iss.valor_centavos, iss.componente_id, iss.parcela, iss.conceito) == (100_000_000, "ISS_MUN", "TOTAL", "LIQUIDO")
        assert json.loads(iss.procedencia)["aba"] == "SICONFI"
        assert vigente("SIOPS", "ISS_TOTAL").valor_centavos == 100_000_000
        # (os códigos fictícios repetem os 6 primeiros dígitos; a conversão de 6 para 7 dígitos foi conferida
        #  com as planilhas reais: reimportá-las sobre a carga da versão 1 dá 0 novos e 0 versões)
        assert vigente("SIOPE", "ISS_PRINCIPAL").parcela == "PRINCIPAL"
        assert vigente("SIOPS", "ICMS_TOTAL", 29).componente_id == "ICMS_UF"  # estado criado pela DCA
        tce = vigente("TCE", "COTA_RECEBIDA_TOTAL")
        assert tce.conceito == "BRUTO" and json.loads(tce.procedencia)["natureza_informada"] == "Bruto publicado"
        assert vigente("SICONFI_DCA", "COMPENSACAO") is None  # fora do art. 115
        compensacao = vigente("SICONFI_DCA", "COTA_COMPENSACAO")  # só a da LC 194 do Município, para o ajuste E4
        assert (compensacao.componente_id, compensacao.parcela, compensacao.estado) == ("COTA_ICMS_MUN", "COMPENSACAO", "ZERO")
        lote_tce = session.get(cf.Lote, resultados["TCE"]["lote"])
        assert lote_tce.data_extracao == datetime(2026, 10, 28)
    # mesmo arquivo: reconhecido; valor alterado: só a diferença vira nova versão
    with Session(engine) as session:
        assert bases_fixas.importar_arquivo(session, "dca.xlsx", planilhas["dca.xlsx"], "teste")["situacao"] == "JA_IMPORTADO"
    alterada = _planilhas_fixas(iss_a=1_100_000.0)["dca.xlsx"]
    with Session(engine) as session:
        r = bases_fixas.importar_arquivo(session, "dca-retificada.xlsx", alterada, "teste")
    assert (r["novos"], r["novas_versoes"]) == (0, 2) and r["repetidos"] > 0  # ISS_TOTAL e ISS_BRUTO mudaram
    with Session(engine) as session:
        novo = session.scalar(select(cf.Registro).where(
            cf.Registro.declaracao_id == "SICONFI_DCA", cf.Registro.campo == "ISS_TOTAL", cf.Registro.id_ente == 9900101,
            cf.Registro.exercicio == 2023, cf.Registro.vigente.is_(True)))
        assert novo.valor_centavos == 110_000_000  # a demonstração já tinha uma versão anterior
        anterior = session.get(cf.Registro, novo.substitui_id)
        assert anterior.valor_centavos == 100_000_000 and not anterior.vigente


def test_bases_de_layout_fixo_pela_tela(tmp_path):
    destino = tmp_path / "tela.sqlite"
    construir(destino)
    planilhas = _planilhas_fixas()
    with TestClient(criar_app(destino)) as cliente:
        _entrar(cliente, destino, "Analista", "ANALISTA", "/")
        pagina = cliente.get("/importar").text
        assert "DCA, SIOPS, SIOPE, Tribunais de Contas, Estados e Banco do Brasil" in pagina
        recusa = cliente.post("/importar/bases", files=[("arquivos", ("x.xlsx", _xlsx({"A": [("a",)]})))])
        assert recusa.status_code == 400 and "layout não reconhecido" in recusa.json()["erro"]
        resposta = cliente.post("/importar/bases", files=[("arquivos", (nome, conteudo)) for nome, conteudo in planilhas.items()])
        assert resposta.json()["ok"] and resposta.json()["reconhecidos"][0] == "DCA — SICONFI"
        import time

        for _ in range(240):
            estado = cliente.get("/validar/estado").json()
            if not estado["rodando"]:
                break
            time.sleep(0.5)
        assert not estado["erro"], estado
        assert estado["tipo"] == "importar_bases" and estado["execucao"]
        assert "Última importação" in cliente.get("/importar").text
    assert not list((tmp_path / "importacoes" / "pendentes").glob("*.xlsx"))  # temporários removidos


def test_pacote_siconfi_enviado_pela_tela(tmp_path):
    import time

    from validacao.conferencia.demo import gerar_pacote_ficticio
    from validacao.conferencia.pacote_siconfi import ARQUIVOS, identificar_csv

    destino = tmp_path / "envio.sqlite"
    construir(destino)
    pasta = gerar_pacote_ficticio(tmp_path / "pacote")
    for chave, nome in ARQUIVOS.items():
        assert identificar_csv((pasta / nome).read_bytes()[:4096]) == chave
    # ZIP com subpasta e nomes trocados: reconhecido pelo cabeçalho
    pacote_zip = tmp_path / "pacote.zip"
    with zipfile.ZipFile(pacote_zip, "w") as z:
        for chave, nome in ARQUIVOS.items():
            z.write(pasta / nome, f"extracao/{chave}-copia.csv")
    with TestClient(criar_app(destino)) as cliente:
        _entrar(cliente, destino, "Analista", "ANALISTA", "/")
        so_rreo = cliente.post("/importar/siconfi/arquivos",
                               files=[("arquivos", ("r.csv", (pasta / ARQUIVOS["rreo"]).read_bytes()))])
        assert so_rreo.status_code == 400 and "obrigatório" in so_rreo.json()["erro"]
        estranho = cliente.post("/importar/siconfi/arquivos", files=[
            ("arquivos", ("b.csv", (pasta / ARQUIVOS["base"]).read_bytes())), ("arquivos", ("x.csv", b"a;b\n1;2\n"))])
        assert estranho.status_code == 400 and "x.csv" in estranho.json()["erro"]
        resposta = cliente.post("/importar/siconfi/arquivos", files=[("arquivos", ("pacote.zip", pacote_zip.read_bytes()))])
        assert resposta.json()["ok"] and len(resposta.json()["reconhecidos"]) == 5
        for _ in range(240):
            estado = cliente.get("/validar/estado").json()
            if not estado["rodando"]:
                break
            time.sleep(0.5)
        assert not estado["erro"] and estado["tipo"] == "importar_siconfi" and estado["execucao"], estado
        assert sorted(p.name for p in (tmp_path / "pacote_siconfi").glob("*.csv")) == sorted(ARQUIVOS.values())
        pagina = cliente.get("/importar").text
        assert "Último pacote enviado pela tela" in pagina and "5 de 5 encontrados" in pagina
    with Session(criar_engine(destino)) as session:
        assert session.scalar(select(func.count()).select_from(cf.Registro).where(cf.Registro.declaracao_id == "SICONFI_RREO")) > 0


def test_pacote_siconfi_em_banco_vazio(tmp_path):
    """Banco novo (ex.: volume vazio na Railway): o pacote não pode falhar por falta do cadastro de fontes."""
    from validacao.cadastro import garantir_ente
    from validacao.conferencia.demo import gerar_pacote_ficticio
    from validacao.conferencia.migracao import preparar
    from validacao.conferencia.pacote_siconfi import importar_pacote
    from validacao.modelos import Ente, EnteCodigoExterno

    engine = criar_engine(tmp_path / "vazio.sqlite")
    preparar(engine)
    resultado = importar_pacote(engine, gerar_pacote_ficticio(tmp_path / "pacote"), "teste", tmp_path)
    assert resultado["SICONFI_RREO"]["situacao"] == "IMPORTADO"
    with Session(engine) as session:
        conhecidos = set(session.scalars(select(Ente.id_ente)))
        assert garantir_ente(session, 29, "ESTADO", "Bahia", conhecidos)  # estado novo entra no cadastro
        assert garantir_ente(session, 2927408, "MUNICIPIO", "Salvador", conhecidos)
        assert not garantir_ente(session, 99, "ESTADO", "Inexistente", conhecidos)
        session.commit()
        assert session.get(Ente, 29).uf == "BA"
        assert session.scalar(select(func.count()).select_from(EnteCodigoExterno).where(EnteCodigoExterno.id_ente == 2927408)) == 4


def test_envio_arquivo_por_arquivo(tmp_path):
    """A tela envia um arquivo por pedido (com novas tentativas) e depois importa pelos tokens."""
    import time

    destino = tmp_path / "envio.sqlite"
    construir(destino)
    planilhas = _planilhas_fixas()
    with TestClient(criar_app(destino)) as cliente:
        _entrar(cliente, destino, "Analista", "ANALISTA", "/")
        tokens = []
        for nome, conteudo in planilhas.items():
            resposta = cliente.post("/importar/envio", files={"arquivo": (nome, conteudo)})
            assert resposta.json()["ok"]
            tokens.append(resposta.json()["token"])
        assert cliente.post("/importar/bases", data={"tokens": ["../../etc"]}).status_code == 400
        assert cliente.post("/importar/bases", data={"tokens": ["0" * 24]}).status_code == 400  # expirado/inexistente
        resposta = cliente.post("/importar/bases", data={"tokens": tokens})
        assert resposta.json()["ok"], resposta.json()
        for _ in range(240):
            estado = cliente.get("/validar/estado").json()
            if not estado["rodando"]:
                break
            time.sleep(0.5)
        assert not estado["erro"] and estado["execucao"]
        # o token de outra pessoa não serve
        outro = cliente.post("/importar/envio", files={"arquivo": ("dca.xlsx", planilhas["dca.xlsx"])}).json()["token"]
        cliente.post("/sair")
        _entrar(cliente, destino, "Outra pessoa", "ANALISTA", "/")
        assert "outro usuário" in cliente.post("/importar/bases", data={"tokens": [outro]}).json()["erro"]
    assert not list((tmp_path / "importacoes" / "pendentes").glob("base-*"))


# ---------------------------------------------------------------- Modelo 3 · funil de validação externa
def _funil(valores, componente="ISS_MUN", parcelas=None, uf="BA", exercicio=2023):
    from validacao.conferencia import funil
    caso = _entrada_modelo2(valores)
    caso.componente, caso.uf, caso.exercicio = componente, uf, exercicio
    contexto = funil.montar_contexto([caso], {(caso.id_ente, exercicio, componente): parcelas or {}})
    return funil.aplicar_funil(caso, contexto)


def test_funil_etapa1_dca_validada_e_corrigida():
    # 1a: DCA coincide com o tribunal (± R$ 10,00)
    r = _funil({"SICONFI_DCA": _v(100_000_000), "TCE": _v(100_000_900)})
    assert r["regra"] == "F1A" and r["valor_proposto"] == 100_000_000 and r["confirmacao_externa"]
    # R$ 10,01 de diferença já não coincide; sem demonstrativos nem correção, vai à etapa 4 (TCE sozinho)
    r = _funil({"SICONFI_DCA": _v(100_000_000), "TCE": _v(100_001_001)})
    assert r["regra"] == "F4" and r["valor_proposto"] == 100_001_001 and not r["confirmacao_externa"]
    # 1b cota-parte: DCA líquida do Fundeb (÷ 0,8) e Fundeb somado (÷ 1,2) -> adota o tribunal
    r = _funil({"SICONFI_DCA": _v(80_000_000), "TCE": _v(100_000_000)}, componente="COTA_ICMS_MUN")
    assert r["regra"] == "F1B" and r["valor_proposto"] == 100_000_000 and r["formula"].startswith("E1")
    r = _funil({"SICONFI_DCA": _v(120_000_000), "TCE": _v(100_000_000)}, componente="COTA_ICMS_MUN")
    assert r["regra"] == "F1B" and r["formula"].startswith("E2")
    # 1b erro de unidade: na multiplicação a tolerância é R$ 1,00 por unidade do fator
    r = _funil({"SICONFI_DCA": _v(1_000_000), "TCE": _v(100_005_000)})
    assert r["regra"] == "F1B" and "× 100" in r["formula"]
    # 1b ISS: deduções não abatidas (DCA = TCE + deduções) e composição incompleta (só o principal)
    r = _funil({"SICONFI_DCA": _v(105_000_000), "TCE": _v(100_000_000)}, parcelas={"OUTRAS_DEDUCOES": -5_000_000})
    assert r["regra"] == "F1B" and r["formula"].startswith("E6") and r["valor_proposto"] == 100_000_000
    r = _funil({"SICONFI_DCA": _v(90_000_000), "TCE": _v(100_000_000)},
               parcelas={"PRINCIPAL": 90_000_000, "MULTAS_JUROS": 4_000_000, "DA_PRINCIPAL": 6_000_000})
    assert r["regra"] == "F1B" and r["formula"].startswith("E5") and "principal" in r["formula"]


def test_funil_etapas_2_3_4_e_pendente():
    # 2a: RREO coincide com o tribunal; adota o RREO (ordem RREO, SIOPS, SIOPE)
    r = _funil({"SICONFI_DCA": _v(50_000_000), "SICONFI_RREO": _v(100_000_000), "SIOPS": _v(100_000_500),
                "TCE": _v(100_000_500)})
    assert r["regra"] == "F2A" and r["fonte"] == "RREO" and r["valor_proposto"] == 100_000_000
    # 2b: SIOPS líquido do Fundeb coincide com o tribunal após ÷ 0,8; adota o tribunal
    r = _funil({"SICONFI_DCA": _v(50_000_000), "SIOPS": _v(80_000_000), "TCE": _v(100_000_000)},
               componente="COTA_ICMS_MUN")
    assert r["regra"] == "F2B" and r["valor_proposto"] == 100_000_000
    # 3a: DCA = RREO = SIOPS, sem confirmação externa
    r = _funil({"SICONFI_DCA": _v(100_000_000), "SICONFI_RREO": _v(100_000_200), "SIOPS": _v(100_000_400)})
    assert r["regra"] == "F3A" and r["valor_proposto"] == 100_000_000 and not r["confirmacao_externa"]
    # 3a sem DCA: dois demonstrativos iguais; adota o primeiro do par
    r = _funil({"SICONFI_DCA": _v(None, estado="AUSENTE"), "SIOPS": _v(70_000_000), "SIOPE": _v(70_000_000)})
    assert r["regra"] == "F3A" and r["fonte"] == "SIOPS"
    # 3b cota-parte: DCA líquida do Fundeb, RREO e SIOPS no bruto; adota o valor não afetado pelo erro
    r = _funil({"SICONFI_DCA": _v(80_000_000), "SICONFI_RREO": _v(100_000_000), "SIOPS": _v(100_000_000)},
               componente="COTA_ICMS_MUN")
    assert r["regra"] == "F3B" and r["fonte"] == "RREO" and r["valor_proposto"] == 100_000_000
    # no ISS, a 3b só admite erro de unidade
    r = _funil({"SICONFI_DCA": _v(80_000_000), "SICONFI_RREO": _v(100_000_000), "SIOPS": _v(100_000_000)})
    assert r["regra"] == "FP" and r["status"] == "PENDENTE" and r["valor_aprovado"] == 80_000_000
    # pendente: sem fonte externa e só duas declarações concordantes
    r = _funil({"SICONFI_DCA": _v(100_000_000), "SICONFI_RREO": _v(100_000_000), "SIOPS": _v(90_000_000)})
    assert r["regra"] == "FP" and r["valor_proposto"] is None


def test_funil_tribunal_publicado_liquido_por_grupo():
    from validacao.conferencia import funil
    casos = []
    for indice in range(5):
        caso = _entrada_modelo2({"SICONFI_DCA": _v(100_000_000), "SIOPS": _v(100_000_000),
                                 "TCE": {**_v(80_000_000), "conceito": "INDEFINIDO"}})
        caso.id_ente, caso.componente, caso.uf = 9900100 + indice, "COTA_ICMS_MUN", "SP"
        casos.append(caso)
    contexto = funil.montar_contexto(casos, {})
    assert ("SP", 2023, "INDEFINIDO") in contexto.grupos_tce_liquido
    r = funil.aplicar_funil(casos[0], contexto)
    assert r["regra"] == "F1A" and "convertido para o bruto" in r["justificativa"]


def test_funil_marcadores_de_duplicidade():
    from validacao.conferencia import funil
    linhas = []
    for id_ente, ano in ((9900201, 2022), (9900202, 2022), (9900201, 2023)):
        caso = _entrada_modelo2({"SICONFI_DCA": _v(5_000_000)})
        caso.id_ente, caso.exercicio = id_ente, ano
        linhas.append({"caso": caso, "funil": funil._resultado(5_000_000, 5_000_000, "DCA", "F3A", "teste")})
    contagem = funil.marcar_duplicidades(linhas)
    assert contagem == {"v4": 2, "v5": 2}
    assert linhas[0]["funil"]["status"] == "AUTOMATICA"  # marcador não altera a decisão


def test_planilha_dos_estados_e_do_bb(tmp_path):
    from openpyxl import Workbook

    from validacao.conferencia import bases_fixas

    destino = tmp_path / "estados.sqlite"
    construir(destino)
    engine = criar_engine(destino)
    with Session(engine) as session:
        bases_fixas.importar_arquivo(session, "dca.xlsx", _planilhas_fixas()["dca.xlsx"], "teste")
    livro = Workbook()
    cota = livro.active
    cota.title = "cota-parte"
    cota.append(("cod_ibge6", "cod_ibge7", "Nome", "ano", "DCA (bruto)", "inf Estados", "inf Estados2", "inf BB"))
    cota.append((990010, 9900101, "Fictício A", 2023, 2_000_000.0, 2_000_005.0, 0, 2_000_000.0))
    cota.append((990010, 9900101, "Fictício A", 2022, 1_000_000.0, "=E2", 1_000_000.0, None))  # fórmula: recusada
    ufs = livro.create_sheet("UFs")
    ufs.append(("cod_ibge", "UF", "tipo_receita", "ano", "DCA (bruto)", "Confaz"))
    ufs.append((29, "BA", "ICMS", 2023, 50_000_000.0, 49_000_000.0))
    livro.create_sheet("explicação")
    buffer = io.BytesIO()
    livro.save(buffer)
    conteudo = buffer.getvalue()
    assert bases_fixas.identificar("qualquer.xlsx", conteudo) == "ESTADOS"
    with Session(engine) as session:
        r = bases_fixas.importar_arquivo(session, "estados.xlsx", conteudo, "teste")
    assert r["situacao"] == "IMPORTADO" and len(r["lotes"]) == 4 and r["ocorrencias"] == 1
    with Session(engine) as session:
        def vigente(declaracao, campo, ente=9900101, ano=2023):
            return session.scalar(select(cf.Registro).where(
                cf.Registro.declaracao_id == declaracao, cf.Registro.campo == campo, cf.Registro.id_ente == ente,
                cf.Registro.exercicio == ano, cf.Registro.vigente.is_(True)))

        sefaz = vigente("SEFAZ", "COTA_RECEBIDA_TOTAL")
        assert (sefaz.valor_centavos, sefaz.componente_id, sefaz.conceito) == (200_000_500, "COTA_ICMS_MUN", "BRUTO")
        assert vigente("SEFAZ", "COTA_RECEBIDA_TOTAL", ano=2022) is None  # a fórmula não vira valor
        assert vigente("SEFAZ_2", "COTA_RECEBIDA_TOTAL").estado == "ZERO"
        assert vigente("BB", "COTA_RECEBIDA_TOTAL", ano=2022) is None and vigente("BB", "COTA_RECEBIDA_TOTAL").valor_centavos == 200_000_000
        confaz = vigente("CONFAZ", "ICMS_TOTAL", 29)
        assert (confaz.componente_id, confaz.conceito) == ("ICMS_UF", "SEM_ADICIONAL")
    with Session(engine) as session:
        assert bases_fixas.importar_arquivo(session, "estados.xlsx", conteudo, "teste")["situacao"] == "JA_IMPORTADO"


def test_confaz_comparado_com_o_adicional_da_dca():
    dca = montar_fonte("SICONFI_DCA", [
        RegistroV(1, "SICONFI_DCA", "ICMS_TOTAL", "TOTAL", "LIQUIDO", 1_050, "VALOR"),
        RegistroV(2, "SICONFI_DCA", "ICMS_BRUTO", "BRUTO", "BRUTO", 1_000, "VALOR"),
        RegistroV(3, "SICONFI_DCA", "ICMS_FECOP", "FECOP", "BRUTO", 60, "VALOR"),
        RegistroV(4, "SICONFI_DCA", "ICMS_FECOP_OUTRAS_DEDUCOES", "FECOP_OUTRAS_DEDUCOES", "DEDUCAO", 10, "VALOR"),
    ])
    confaz = montar_fonte("CONFAZ", [RegistroV(5, "CONFAZ", "ICMS_TOTAL", "TOTAL", "SEM_ADICIONAL", 1_000, "VALOR")])
    c = comparar(dca, confaz, "LIQUIDO")
    assert c.situacao == "RESSALVA" and c.valor_fonte == 1_050 and c.absoluta == 0 and "FECOP" in c.motivo


def test_funil_cota_parte_com_bb_sefaz_e_compensacao():
    # 1a pelo BB quando o tribunal diverge
    r = _funil({"SICONFI_DCA": _v(100_000_000), "TCE": _v(90_000_000), "BB": _v(100_000_500)}, componente="COTA_ICMS_MUN")
    assert r["regra"] == "F1A" and "BB" in r["justificativa"]
    # 1b: com mais de uma fonte coincidente após a correção, prevalece a ordem Sefaz, BB, TCE
    r = _funil({"SICONFI_DCA": _v(80_000_000), "TCE": _v(100_000_000), "BB": _v(100_000_000)}, componente="COTA_ICMS_MUN")
    assert r["regra"] == "F1B" and r["fonte"] == "BB"
    r = _funil({"SICONFI_DCA": _v(80_000_000), "SEFAZ": _v(100_000_000), "BB": _v(100_000_000)}, componente="COTA_ICMS_MUN")
    assert r["regra"] == "F1B" and r["fonte"] == "Sefaz"
    # 1b E4b: DCA + compensação registrada à parte = fonte agregada; adota a DCA
    from validacao.conferencia import funil
    caso = _entrada_modelo2({"SICONFI_DCA": _v(100_000_000), "BB": _v(103_000_000)})
    caso.componente, caso.uf, caso.exercicio = "COTA_ICMS_MUN", "BA", 2023
    contexto = funil.montar_contexto([caso], {}, {(caso.id_ente, 2023): 3_000_000})
    r = funil.aplicar_funil(caso, contexto)
    assert r["regra"] == "F1B" and r["fonte"] == "DCA" and r["valor_proposto"] == 100_000_000 and r["formula"].startswith("E4b")
    # 4: sem demonstrativos, fonte externa sozinha na ordem Sefaz, BB, TCE
    r = _funil({"SICONFI_DCA": _v(None, estado="AUSENTE"), "TCE": _v(69_000_000), "SEFAZ": _v(70_000_000),
                "BB": _v(71_000_000)}, componente="COTA_ICMS_MUN")
    assert r["regra"] == "F4" and r["fonte"] == "Sefaz"
    # no ISS, Sefaz e BB não são fontes de validação
    r = _funil({"SICONFI_DCA": _v(100_000_000), "BB": _v(100_000_000)})
    assert r["regra"] == "FP"


def test_funil_grupo_liquido_pela_sefaz_e_verificacoes():
    from validacao.conferencia import funil
    casos, linhas = [], []
    for indice in range(5):
        for ano in (2021, 2022, 2023):
            sefaz = 100_000_000 if not (indice == 0 and ano == 2023) else 50_000_000
            caso = _entrada_modelo2({"SICONFI_DCA": _v(100_000_000), "SIOPS": _v(125_000_000), "SEFAZ": _v(sefaz),
                                     "TCE": {**_v(80_000_000), "conceito": "INDEFINIDO"}})
            caso.id_ente, caso.componente, caso.uf, caso.exercicio = 9900300 + indice, "COTA_ICMS_MUN", "SP", ano
            caso.nome_ente = f"Município {indice}"
            casos.append(caso)
    contexto = funil.montar_contexto(casos, {})
    assert ("SP", 2022, "INDEFINIDO") in contexto.grupos_tce_liquido  # 0,8 da Sefaz (o SIOPS daria 0,64)
    assert contexto.base_grupo_tce[("SP", 2022, "INDEFINIDO")] == "Sefaz"
    for caso in casos:
        linhas.append({"caso": caso, "funil": funil.aplicar_funil(caso, contexto)})
    assert linhas[0]["funil"]["regra"] == "F1A" and "TCE ÷ Sefaz" in linhas[0]["funil"]["justificativa"]
    contagem = funil.marcar_verificacoes(linhas)
    marcados = [l for l in linhas if l["funil"]["marcadores"]]
    assert contagem["v1"] == 1 and contagem["v6"] == 1
    # V4: em 2021 e 2022 a Sefaz informa o mesmo valor a todos (legítimo); em 2023, não
    v4 = {l["caso"].exercicio for l in linhas if any(m.startswith("V4") for m in l["funil"]["marcadores"])}
    assert v4 == {2023} and contagem["v4"] == 5
    v1 = [l for l in marcados if any(m.startswith("V1") for m in l["funil"]["marcadores"])]
    assert [(l["caso"].id_ente, l["caso"].exercicio) for l in v1] == [(9900300, 2023)]
    assert v1[0]["funil"]["status"] == "AUTOMATICA"  # marcador não altera a decisão


def test_modelo2_padrao_fundeb_usa_tolerancia_de_1pct():
    # DCA = 0,804 do bruto (0,5% fora dos 80% exatos): ainda é cota líquida do FUNDEB → E2E
    caso = _cota({"SICONFI_DCA": _v(80_400_000, "REFERENCIA"), "SEFAZ": _v(100_000_000), "BB": _v(100_000_000),
                  "SIOPE": _v(100_000_000), "SIOPS": _v(100_000_000)})
    resultado = simulacao.aplicar_evidencia(caso, politica="M2.5")
    assert resultado["regra"] == "E2E" and resultado["valor_proposto"] == 100_000_000
    # M2.6 (R6): DCA ÷ 0,8 perto de fonte externa → adota a fonte externa
    resultado = simulacao.aplicar_evidencia(caso)
    assert resultado["regra"] == "E2L" and resultado["valor_proposto"] == 100_000_000
    # fora da faixa (0,83 do bruto): não é o padrão FUNDEB
    assert not simulacao._padrao_fundeb(83_000_000, 100_000_000) and simulacao._padrao_fundeb(80_700_000, 100_000_000)


# ------------------------------------------------------------------ Modelo 2 · M2.6

def _cota_m26(valores, uf="BA", exercicio=2023):
    caso = _cota(valores)
    caso.uf, caso.exercicio = uf, exercicio
    return caso


def test_m26_r0_tribunal_liquido_volta_ao_bruto():
    caso = _cota_m26({"SICONFI_DCA": _v(10_000_000, "REFERENCIA"), "TCE": _v(8_000_000), "SEFAZ": _v(10_000_000)})
    contexto = _contexto(tce_liquido={("BA", 2023)})
    assert dict(simulacao._fontes_comparaveis(caso, contexto, frozenset(), True))["TCE"] == 10_000_000
    assert dict(simulacao._fontes_comparaveis(caso, _contexto(), frozenset(), True))["TCE"] == 8_000_000
    # já igual ao pagador: não converte
    igual = _cota_m26({"SICONFI_DCA": _v(10_000_000, "REFERENCIA"), "TCE": _v(8_000_000), "SEFAZ": _v(8_000_000)})
    assert dict(simulacao._fontes_comparaveis(igual, contexto, frozenset(), True))["TCE"] == 8_000_000


def test_m26_r7_iss_usa_tribunal_registrado():
    tce = {**_v(100_000_000), "normalizado": 97_000_000}
    caso = _entrada_modelo2({"SICONFI_DCA": _v(100_000_000, "REFERENCIA"), "SIOPS": _v(100_000_000), "TCE": tce})
    assert dict(simulacao._fontes_comparaveis(caso, _contexto(), frozenset(), True))["TCE"] == 100_000_000
    assert dict(simulacao._fontes_comparaveis(caso, _contexto(), frozenset(), False))["TCE"] == 97_000_000


def test_m26_r2_fonte_pagadora():
    # Sefaz e BB concordes decidem a cota-parte bruta
    troca = simulacao.aplicar_evidencia(_cota_m26({
        "SICONFI_DCA": _v(10_500_000, "REFERENCIA"), "SICONFI_RREO": _v(10_500_000), "SIOPE": _v(10_500_000),
        "SEFAZ": _v(10_000_000), "BB": _v(10_010_000)}), _contexto())
    assert troca["regra"] == "E2P" and troca["valor_proposto"] in (10_000_000, 10_010_000)
    # DCA igual ao pagador, mas presa por validador: a confirmação externa a libera (E1P)
    presa = simulacao.aplicar_evidencia(_cota_m26({
        "SICONFI_DCA": _v(10_000_000, "REFERENCIA"), "SEFAZ": _v(10_000_000), "BB": _v(10_000_000)}),
        _contexto(validadores={1: {"V-05": "repetido"}}))
    assert presa["regra"] == "E1P" and presa["status"] == "AUTOMATICA" and presa["valor_proposto"] == 10_000_000
    # tribunal confirma a DCA e diverge do pagador: vale a balança de pesos (não E2P)
    tce = simulacao.aplicar_evidencia(_cota_m26({
        "SICONFI_DCA": _v(10_500_000, "REFERENCIA"), "TCE": _v(10_500_000), "SIOPE": _v(10_500_000),
        "SEFAZ": _v(10_000_000), "BB": _v(10_000_000)}), _contexto())
    assert not tce["regra"].startswith("E2P")
    # pagador sozinho só vale confirmado por outra fonte
    so = simulacao.aplicar_evidencia(_cota_m26({
        "SICONFI_DCA": _v(10_500_000, "REFERENCIA"), "SICONFI_RREO": _v(10_500_000), "SEFAZ": _v(10_000_000)}), _contexto())
    assert not so["regra"].startswith("E2P")


def test_m26_r3_externa_confirmada_e_desempate_iss():
    tce = {**_v(9_000_000), "normalizado": 8_990_000}
    resultado = simulacao.aplicar_evidencia(_entrada_modelo2({
        "SICONFI_DCA": _v(9_500_000, "REFERENCIA"), "SICONFI_MSC": _v(9_500_000), "SICONFI_RREO": _v(9_500_000),
        "SIOPS": _v(8_995_000), "TCE": tce}), _contexto())
    antes = simulacao.aplicar_evidencia(_entrada_modelo2({
        "SICONFI_DCA": _v(9_500_000, "REFERENCIA"), "SICONFI_MSC": _v(9_500_000), "SICONFI_RREO": _v(9_500_000),
        "SIOPS": _v(8_995_000), "TCE": tce}), _contexto(), politica="M2.5")
    assert antes["regra"] == "E1D"  # a balança sozinha mantinha a DCA pela faixa de 10%
    assert resultado["regra"] == "E2X"
    assert resultado["valor_proposto"] == 9_000_000 and resultado["fonte"] == "TCE"  # valor registrado do tribunal
    # fonte externa que confirma a DCA impede a troca
    mantem = simulacao.aplicar_evidencia(_entrada_modelo2({
        "SICONFI_DCA": _v(9_500_000, "REFERENCIA"), "TCE": _v(9_500_000), "SIOPS": _v(9_000_000),
        "SIOPE": _v(9_000_000), "SICONFI_RREO": _v(9_000_000)}), _contexto())
    assert mantem["regra"] != "E2X"


def test_m26_r5_sugestao_no_pendente():
    base = {"SICONFI_DCA": _v(10_000_000, "REFERENCIA"), "SIOPE": _v(13_000_000), "SIOPS": _v(13_000_000)}
    iss = simulacao.aplicar_evidencia(_entrada_modelo2(base), _contexto())
    assert iss["status"] == "PENDENTE" and iss["valor_proposto"] == 13_000_000 and iss["valor_aprovado"] == 10_000_000
    # fonte externa a até 1% da DCA: a sugestão fica na DCA
    perto = simulacao.aplicar_evidencia(_entrada_modelo2({**base, "TCE": _v(10_080_000)}), _contexto())
    assert perto["valor_proposto"] == 10_000_000
    # ICMS estadual: sem sugestão
    uf = _entrada_modelo2(base, esfera="ESTADO"); uf.componente = "ICMS_UF"
    estadual = simulacao.aplicar_evidencia(uf, _contexto())
    assert estadual["valor_proposto"] in (None, 10_000_000)
    # cota-parte: o grupo sugerido precisa de fonte externa (ou estar a até 1% de uma)
    cota = simulacao.aplicar_evidencia(_cota_m26({**base, "SEFAZ": _v(12_000_000)}), _contexto())
    assert cota["status"] == "PENDENTE" and cota["valor_proposto"] == 12_000_000


def test_m26_r6_dca_liquida():
    # DCA ÷ 0,8 perto de uma fonte externa, confirmada por outra: adota o grupo externo
    grupo = simulacao.aplicar_evidencia(_cota_m26({
        "SICONFI_DCA": _v(8_000_000, "REFERENCIA"), "SICONFI_RREO": _v(8_000_000), "SIOPE": _v(8_000_000),
        "TCE": _v(10_200_000), "SIOPS": _v(10_200_000)}), _contexto())
    assert grupo["regra"] == "E2L" and grupo["valor_proposto"] == 10_200_000
    # sem confirmação externa: DCA ÷ 0,8, sujeita a visto
    so = simulacao.aplicar_evidencia(_cota_m26({
        "SICONFI_DCA": _v(8_000_000, "REFERENCIA"), "SICONFI_RREO": _v(8_000_000), "TCE": _v(10_200_000)}), _contexto(),
        politica="M2.6")
    assert so["regra"] == "E2L" and so["status"] == "VISTO" and so["valor_proposto"] == 10_000_000


def test_m26_r1_deducao_nao_confirma_dca_na_cota():
    contexto = _contexto(parcelas={(9900999, 2023, "COTA_ICMS_MUN", "SICONFI_DCA"): {"OUTRAS_DEDUCOES": 600_000}})
    valores = {"SICONFI_DCA": _v(10_000_000, "REFERENCIA"), "SIOPE": _v(10_600_000), "SIOPS": _v(10_600_000),
               "SICONFI_RREO": _v(10_600_000), "SICONFI_MSC": _v(10_600_000)}
    antes = simulacao.aplicar_evidencia(_cota_m26(valores), contexto, politica="M2.5")
    depois = simulacao.aplicar_evidencia(_cota_m26(valores), contexto)
    assert antes["peso_dca"] > 0 and antes["regra"].startswith("E1")
    assert depois["valor_proposto"] != 10_000_000 or depois["status"] == "PENDENTE"


# ------------------------------------------------------------------ Modelo 2 · M2.7

def test_m27_pendencia_imaterial_resolvida_e_material_continua():
    valores = {"SICONFI_DCA": _v(10_000_000, "REFERENCIA"), "SIOPE": _v(13_000_000), "SIOPS": _v(13_000_000)}
    # ente grande, diferença pequena perto do total: adota a sugestão automaticamente
    imaterial = _contexto(receita_media_ente={9900999: 100_000_000}, anos_componente={"ISS_MUN": 7},
                          total_nacional=10**15)
    r = simulacao.aplicar_evidencia(_entrada_modelo2(valores), imaterial)
    assert r["status"] == "AUTOMATICA" and r["regra"] == "E4+IMAT" and r["valor_aprovado"] == 13_000_000
    assert simulacao.aplicar_evidencia(_entrada_modelo2(valores), imaterial, politica="M2.6")["status"] == "PENDENTE"
    # a mesma diferença num ente pequeno (≥ 5% da receita média) continua pendente
    material = _contexto(receita_media_ente={9900999: 5_000_000}, anos_componente={"ISS_MUN": 7}, total_nacional=10**15)
    m = simulacao.aplicar_evidencia(_entrada_modelo2(valores), material)
    assert m["status"] == "PENDENTE" and "Pendência material" in m["justificativa"]
    # sem como medir o efeito (sem receita do ente): continua pendente
    assert simulacao.aplicar_evidencia(_entrada_modelo2(valores), _contexto())["status"] == "PENDENTE"


def test_m27_conflito_imaterial_mantem_dca():
    valores = {"SICONFI_DCA": _v(10_000_000, "REFERENCIA"), "SIOPE": _v(10_000_000), "SIOPS": _v(10_000_000),
               "SICONFI_RREO": _v(10_000_000), "TCE": _v(9_000_000), "SEFAZ": _v(9_000_000), "BB": _v(9_000_000)}
    contexto = _contexto(receita_media_ente={9900999: 10_000_000_000}, anos_componente={"ISS_MUN": 7}, total_nacional=10**15)
    antes = simulacao.aplicar_evidencia(_entrada_modelo2(valores), contexto, politica="M2.6")
    depois = simulacao.aplicar_evidencia(_entrada_modelo2(valores), contexto)
    if antes["regra"].startswith("E5"):
        assert depois["regra"] == "E5+IMAT" and depois["valor_aprovado"] == 10_000_000
    assert "VISTO" not in {depois["status"]}
