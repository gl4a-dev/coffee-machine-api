from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.api.deps import OPERADOR_KEY, get_repository
from app.api.main import app
from app.data.setup import restore_setup_data
from app.domain.models import MachineStateEnum, Order, OrderStatusEnum
from app.repositories.json_repository import JsonCoffeeMachineRepository

HEADERS = {"Authorization": f"Bearer {OPERADOR_KEY}"}


@pytest.fixture
def client_e_repo(tmp_path):
    """TestClient isolado, com os JSONs em um diretório temporário."""
    restore_setup_data(tmp_path)
    repo = JsonCoffeeMachineRepository(tmp_path)

    app.dependency_overrides[get_repository] = lambda: repo

    with TestClient(app) as test_client:
        yield test_client, repo

    app.dependency_overrides.clear()


def _definir_estado(repo, estado, contador=0):
    state = repo.get_state()
    state.estado = estado
    state.contador_limpeza = contador
    repo.update_state(state)


def _salvar_pedido(repo, produto_id, nome, preco, status=OrderStatusEnum.CONCLUIDO):
    repo.save_order(
        Order(
            produto_id=produto_id,
            produto_nome=nome,
            acucar=0,
            preco=Decimal(preco),
            status=status,
            previsao_termino=datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc),
        )
    )


# --- RN11: todas as rotas novas exigem token ----------------------------

ROTAS_PROTEGIDAS = [
    ("post", "/operador/estoque/reabastecer", {"item": "agua", "quantidade": 10}),
    ("put", "/operador/produtos/1/preco", {"preco": 5.0}),
    ("post", "/operador/manutencao", {"ativar": True}),
    ("post", "/operador/limpeza", None),
    ("get", "/operador/relatorio", None),
]


@pytest.mark.parametrize("metodo,rota,corpo", ROTAS_PROTEGIDAS)
def test_rotas_do_operador_sem_token_retornam_401(client_e_repo, metodo, rota, corpo):
    client, _ = client_e_repo

    response = getattr(client, metodo)(rota, json=corpo) if corpo else getattr(client, metodo)(rota)

    assert response.status_code == 401


@pytest.mark.parametrize("metodo,rota,corpo", ROTAS_PROTEGIDAS)
def test_rotas_do_operador_token_invalido_retornam_401(client_e_repo, metodo, rota, corpo):
    client, _ = client_e_repo
    headers = {"Authorization": "Bearer chave-errada"}

    if corpo:
        response = getattr(client, metodo)(rota, json=corpo, headers=headers)
    else:
        response = getattr(client, metodo)(rota, headers=headers)

    assert response.status_code == 401
    assert response.json()["detail"]["erro"] == "NAO AUTORIZADO"


# --- Manutenção e limpeza ------------------------------------------------

def test_fluxo_manutencao_limpeza_e_reabastecimento(client_e_repo):
    """Fluxo completo do operador: limpeza pendente -> manutenção -> limpar/repor -> PRONTA."""
    client, repo = client_e_repo
    _definir_estado(repo, MachineStateEnum.AGUARDANDO_LIMPEZA, contador=30)
    stock = repo.get_stock()
    stock.leite.atual = 100
    repo.update_stock(stock)

    r = client.post("/operador/manutencao", json={"ativar": True}, headers=HEADERS)
    assert r.status_code == 200
    assert r.json()["estado"] == "MANUTENCAO"

    r = client.post("/operador/estoque/reabastecer", json={"item": "leite", "quantidade": 900}, headers=HEADERS)
    assert r.status_code == 200
    assert r.json()["reservatorio"]["atual"] == 1000

    r = client.post("/operador/limpeza", headers=HEADERS)
    assert r.status_code == 200
    assert r.json()["contador_limpeza"] == 0

    r = client.post("/operador/manutencao", json={"ativar": False}, headers=HEADERS)
    assert r.status_code == 200
    assert r.json()["estado"] == "PRONTA"

    assert client.get("/status").json()["estado"] == "PRONTA"


def test_sair_da_manutencao_sem_limpar_volta_a_aguardando_limpeza(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, MachineStateEnum.AGUARDANDO_LIMPEZA, contador=30)

    client.post("/operador/manutencao", json={"ativar": True}, headers=HEADERS)
    r = client.post("/operador/manutencao", json={"ativar": False}, headers=HEADERS)

    assert r.status_code == 200
    assert r.json()["estado"] == "AGUARDANDO_LIMPEZA"


def test_entrar_em_manutencao_enquanto_prepara_retorna_409(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, MachineStateEnum.PREPARANDO)

    r = client.post("/operador/manutencao", json={"ativar": True}, headers=HEADERS)

    assert r.status_code == 409
    assert r.json()["detail"]["erro"] == "MANUTENCAO_NAO_PERMITIDA"


def test_sair_da_manutencao_sem_estar_nela_retorna_409(client_e_repo):
    client, _ = client_e_repo

    r = client.post("/operador/manutencao", json={"ativar": False}, headers=HEADERS)

    assert r.status_code == 409
    assert r.json()["detail"]["erro"] == "FORA_DE_MANUTENCAO"


def test_manutencao_corpo_invalido_retorna_422(client_e_repo):
    client, _ = client_e_repo

    r = client.post("/operador/manutencao", json={}, headers=HEADERS)

    assert r.status_code == 422


def test_limpeza_fora_de_manutencao_retorna_409(client_e_repo):
    client, _ = client_e_repo

    r = client.post("/operador/limpeza", headers=HEADERS)

    assert r.status_code == 409
    assert r.json()["detail"]["erro"] == "LIMPEZA_FORA_DE_MANUTENCAO"


# --- Reabastecimento -----------------------------------------------------

def test_reabastecer_fora_de_manutencao_retorna_409(client_e_repo):
    client, repo = client_e_repo
    stock = repo.get_stock()
    stock.agua.atual = 1000
    repo.update_stock(stock)

    r = client.post("/operador/estoque/reabastecer", json={"item": "agua", "quantidade": 100}, headers=HEADERS)

    assert r.status_code == 409
    assert repo.get_stock().agua.atual == 1000


def test_reabastecer_acima_da_capacidade_retorna_422(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, MachineStateEnum.MANUTENCAO)

    r = client.post("/operador/estoque/reabastecer", json={"item": "agua", "quantidade": 1}, headers=HEADERS)

    assert r.status_code == 422
    assert r.json()["detail"]["erro"] == "REABASTECIMENTO_ACIMA_DA_CAPACIDADE"


def test_reabastecer_item_invalido_retorna_400(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, MachineStateEnum.MANUTENCAO)

    r = client.post("/operador/estoque/reabastecer", json={"item": "pao", "quantidade": 1}, headers=HEADERS)

    assert r.status_code == 400
    assert r.json()["detail"]["erro"] == "ITEM_INVALIDO"


def test_reabastecer_quantidade_negativa_retorna_400(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, MachineStateEnum.MANUTENCAO)

    r = client.post("/operador/estoque/reabastecer", json={"item": "agua", "quantidade": -10}, headers=HEADERS)

    assert r.status_code == 400
    assert r.json()["detail"]["erro"] == "QUANTIDADE_INVALIDA"


def test_reabastecer_reflete_na_consulta_de_estoque(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, MachineStateEnum.MANUTENCAO)
    stock = repo.get_stock()
    stock.copos.atual = 5
    repo.update_stock(stock)

    antes = client.get("/operador/estoque", headers=HEADERS).json()["reservatorios"]
    assert next(i for i in antes if i["item"] == "copos")["nivelBaixo"] is True

    client.post("/operador/estoque/reabastecer", json={"item": "copos", "quantidade": 45}, headers=HEADERS)

    depois = client.get("/operador/estoque", headers=HEADERS).json()["reservatorios"]
    copos = next(i for i in depois if i["item"] == "copos")
    assert copos["atual"] == 50
    assert copos["nivelBaixo"] is False


# --- Preço ---------------------------------------------------------------

def test_alterar_preco_reflete_no_cardapio(client_e_repo):
    client, _ = client_e_repo

    r = client.put("/operador/produtos/1/preco", json={"preco": 4.75}, headers=HEADERS)

    assert r.status_code == 200
    assert r.json()["preco"] == 4.75

    cardapio = client.get("/produtos").json()
    assert next(b for b in cardapio if b["id"] == 1)["preco"] == 4.75


def test_alterar_preco_bebida_inexistente_retorna_404(client_e_repo):
    client, _ = client_e_repo

    r = client.put("/operador/produtos/99/preco", json={"preco": 5.0}, headers=HEADERS)

    assert r.status_code == 404
    assert r.json()["detail"]["erro"] == "BEBIDA_NAO_ENCONTRADA"


@pytest.mark.parametrize("preco", [0, -3, 4.999])
def test_alterar_preco_invalido_retorna_400(client_e_repo, preco):
    client, repo = client_e_repo

    r = client.put("/operador/produtos/1/preco", json={"preco": preco}, headers=HEADERS)

    assert r.status_code == 400
    assert r.json()["detail"]["erro"] == "PRECO_INVALIDO"
    assert repo.get_drink_by_id(1).preco == Decimal("4.00")


# --- Relatório -----------------------------------------------------------

def test_relatorio_por_periodo_ignora_cancelados(client_e_repo):
    client, repo = client_e_repo
    _salvar_pedido(repo, 4, "Cappuccino", "6.50")
    _salvar_pedido(repo, 1, "Café expresso", "4.00")
    _salvar_pedido(repo, 1, "Café expresso", "4.00")
    _salvar_pedido(repo, 5, "Chocolate quente", "7.00", status=OrderStatusEnum.CANCELADO)

    r = client.get("/operador/relatorio", params={"inicio": "2026-12-01", "fim": "2026-12-31"}, headers=HEADERS)

    assert r.status_code == 200
    corpo = r.json()
    assert corpo["periodo"] == {"inicio": "2026-12-01", "fim": "2026-12-31"}
    assert corpo["quantidade_total"] == 3
    assert corpo["faturamento_total"] == 14.5
    assert corpo["por_bebida"] == [
        {"produto_id": 1, "produto_nome": "Café expresso", "quantidade": 2, "faturamento": 8.0},
        {"produto_id": 4, "produto_nome": "Cappuccino", "quantidade": 1, "faturamento": 6.5},
    ]


def test_relatorio_fora_do_periodo_retorna_zerado(client_e_repo):
    client, repo = client_e_repo
    _salvar_pedido(repo, 1, "Café expresso", "4.00")

    r = client.get("/operador/relatorio", params={"inicio": "2026-01-01", "fim": "2026-01-31"}, headers=HEADERS)

    assert r.status_code == 200
    assert r.json()["quantidade_total"] == 0
    assert r.json()["por_bebida"] == []


def test_relatorio_periodo_invertido_retorna_400(client_e_repo):
    client, _ = client_e_repo

    r = client.get("/operador/relatorio", params={"inicio": "2026-12-31", "fim": "2026-12-01"}, headers=HEADERS)

    assert r.status_code == 400
    assert r.json()["detail"]["erro"] == "PERIODO_INVALIDO"


def test_relatorio_data_mal_formatada_retorna_422(client_e_repo):
    client, _ = client_e_repo

    r = client.get("/operador/relatorio", params={"inicio": "ontem"}, headers=HEADERS)

    assert r.status_code == 422
