from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_repository
from app.api.main import app
from app.data.setup import restore_setup_data
from app.domain.models import MachineStateEnum, Order, OrderStatusEnum
from app.repositories.json_repository import JsonCoffeeMachineRepository
from app.services.order_service import OrderService

CAPPUCCINO = 4
CHOCOLATE_QUENTE = 5


@pytest.fixture
def client_e_repo(tmp_path):
    """TestClient isolado, com os arquivos JSON num diretório temporário."""
    restore_setup_data(tmp_path)
    repo = JsonCoffeeMachineRepository(tmp_path)
    app.dependency_overrides[get_repository] = lambda: repo

    with TestClient(app) as test_client:
        yield test_client, repo

    app.dependency_overrides.clear()


def _definir_estado(repo, **campos):
    """Altera campos do estado da máquina direto no repositório."""
    repo.update_state(repo.get_state().model_copy(update=campos))


def _zerar_item_estoque(repo, item):
    stock = repo.get_stock()
    getattr(stock, item).atual = 0
    repo.update_stock(stock)


def _vencer_preparo(repo):
    """Simula que o tempo de preparo já passou, sem esperar de verdade."""
    passado = datetime.now(timezone.utc) - timedelta(seconds=1)
    _definir_estado(repo, previsao_termino=passado)
    for pedido in repo.get_all_orders():
        if pedido.status == OrderStatusEnum.EM_PREPARO:
            pedido.previsao_termino = passado
            repo.update_order(pedido.id, pedido)


# ----------------------------------------------------------------------
# Caminho feliz (RN03 e RN04): exemplo de fluxo do enunciado
# ----------------------------------------------------------------------
def test_criar_pedido_cappuccino_debita_credito_e_estoque(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, credito=Decimal("10.00"))
    antes = repo.get_stock()

    response = client.post("/pedidos", json={"produtoId": CAPPUCCINO, "acucar": 2})

    assert response.status_code == 201
    dados = response.json()
    assert dados["id"] == 1
    assert dados["produto_nome"] == "Cappuccino"
    assert dados["acucar"] == 2
    assert dados["preco"] == 6.5
    assert dados["status"] == "EM_PREPARO"
    assert dados["credito_restante"] == 3.5

    depois = repo.get_stock()
    assert depois.agua.atual == antes.agua.atual - 40
    assert depois.cafe.atual == antes.cafe.atual - 8
    assert depois.leite.atual == antes.leite.atual - 100
    assert depois.chocolate.atual == antes.chocolate.atual - 5
    assert depois.acucar.atual == antes.acucar.atual - 10
    assert depois.copos.atual == antes.copos.atual - 1

    estado = repo.get_state()
    assert estado.estado == MachineStateEnum.PREPARANDO
    assert estado.credito == Decimal("3.50")
    assert estado.previsao_termino is not None

    pedido = repo.get_order_by_id(1)
    assert pedido.status == OrderStatusEnum.EM_PREPARO


def test_previsao_termino_soma_tempo_de_preparo(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, credito=Decimal("10.00"))
    inicio = datetime.now(timezone.utc)

    response = client.post("/pedidos", json={"produtoId": CAPPUCCINO, "acucar": 0})

    previsao = datetime.fromisoformat(response.json()["previsao_termino"])
    assert timedelta(seconds=11) <= previsao - inicio <= timedelta(seconds=13)


def test_aceita_produto_id_em_snake_case_e_acucar_padrao_zero(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, credito=Decimal("4.00"))
    acucar_antes = repo.get_stock().acucar.atual

    response = client.post("/pedidos", json={"produto_id": 1})

    assert response.status_code == 201
    assert response.json()["acucar"] == 0
    assert response.json()["credito_restante"] == 0.0
    assert repo.get_stock().acucar.atual == acucar_antes


# ----------------------------------------------------------------------
# Erros de entrada (400 / 404 / 422)
# ----------------------------------------------------------------------
@pytest.mark.parametrize("acucar", [-1, 4])
def test_acucar_fora_do_intervalo_retorna_400(client_e_repo, acucar):
    client, repo = client_e_repo
    _definir_estado(repo, credito=Decimal("10.00"))

    response = client.post("/pedidos", json={"produtoId": 1, "acucar": acucar})

    assert response.status_code == 400
    assert response.json()["detail"]["erro"] == "ACUCAR_INVALIDO"
    assert repo.get_all_orders() == []


def test_bebida_inexistente_retorna_404(client_e_repo):
    client, _ = client_e_repo

    response = client.post("/pedidos", json={"produtoId": 99, "acucar": 0})

    assert response.status_code == 404
    assert response.json()["detail"]["erro"] == "BEBIDA_NAO_ENCONTRADA"


def test_corpo_sem_produto_retorna_422(client_e_repo):
    client, _ = client_e_repo

    response = client.post("/pedidos", json={"acucar": 1})

    assert response.status_code == 422


# ----------------------------------------------------------------------
# Estado da máquina (RN02, RN04, RN07, RN08)
# ----------------------------------------------------------------------
def test_novo_pedido_durante_preparo_retorna_409(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, credito=Decimal("20.00"))
    client.post("/pedidos", json={"produtoId": CAPPUCCINO, "acucar": 2})

    response = client.post("/pedidos", json={"produtoId": 1, "acucar": 0})

    assert response.status_code == 409
    assert response.json()["detail"]["erro"] == "MAQUINA_OCUPADA"
    assert repo.get_state().credito == Decimal("13.50")  # nada foi debitado


@pytest.mark.parametrize(
    "estado", [MachineStateEnum.MANUTENCAO, MachineStateEnum.AGUARDANDO_LIMPEZA]
)
def test_maquina_indisponivel_retorna_503(client_e_repo, estado):
    client, repo = client_e_repo
    _definir_estado(repo, estado=estado, credito=Decimal("10.00"))

    response = client.post("/pedidos", json={"produtoId": 1, "acucar": 0})

    assert response.status_code == 503
    assert response.json()["detail"]["erro"] == "MAQUINA_INDISPONIVEL"


def test_novo_pedido_apos_fim_do_preparo_e_aceito(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, credito=Decimal("20.00"))
    client.post("/pedidos", json={"produtoId": CAPPUCCINO, "acucar": 2})
    _vencer_preparo(repo)

    response = client.post("/pedidos", json={"produtoId": 1, "acucar": 0})

    assert response.status_code == 201
    assert response.json()["id"] == 2
    assert repo.get_order_by_id(1).status == OrderStatusEnum.CONCLUIDO
    assert repo.get_state().contador_limpeza == 1


def test_trigesimo_preparo_bloqueia_para_limpeza(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, credito=Decimal("10.00"), contador_limpeza=29)
    client.post("/pedidos", json={"produtoId": 1, "acucar": 0})
    _vencer_preparo(repo)

    response = client.post("/pedidos", json={"produtoId": 1, "acucar": 0})

    assert response.status_code == 503
    estado = repo.get_state()
    assert estado.contador_limpeza == 30
    assert estado.estado == MachineStateEnum.AGUARDANDO_LIMPEZA


def test_pedido_cancelado_nao_conta_para_limpeza(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, credito=Decimal("10.00"))
    client.post("/pedidos", json={"produtoId": 1, "acucar": 0})
    client.post("/pedidos/1/cancelar")

    response = client.post("/pedidos", json={"produtoId": 1, "acucar": 0})

    assert response.status_code == 201
    assert repo.get_state().contador_limpeza == 0


# ----------------------------------------------------------------------
# Crédito e estoque (RN02)
# ----------------------------------------------------------------------
def test_credito_insuficiente_retorna_402(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, credito=Decimal("3.50"))

    response = client.post("/pedidos", json={"produtoId": CHOCOLATE_QUENTE, "acucar": 0})

    assert response.status_code == 402
    detalhe = response.json()["detail"]
    assert detalhe["erro"] == "CREDITO_INSUFICIENTE"
    assert detalhe["mensagem"] == "Crédito de R$ 3,50 não cobre o preço de R$ 7,00."
    assert repo.get_state().estado == MachineStateEnum.PRONTA


@pytest.mark.parametrize("item", ["agua", "leite", "chocolate", "copos"])
def test_estoque_insuficiente_retorna_409(client_e_repo, item):
    client, repo = client_e_repo
    _definir_estado(repo, credito=Decimal("10.00"))
    _zerar_item_estoque(repo, item)

    response = client.post("/pedidos", json={"produtoId": CAPPUCCINO, "acucar": 0})

    assert response.status_code == 409
    detalhe = response.json()["detail"]
    assert detalhe["erro"] == "ESTOQUE_INSUFICIENTE"
    assert item in detalhe["mensagem"]
    assert repo.get_state().credito == Decimal("10.00")


def test_acucar_insuficiente_retorna_409_mas_sem_acucar_e_aceito(client_e_repo):
    client, repo = client_e_repo
    _definir_estado(repo, credito=Decimal("10.00"))
    stock = repo.get_stock()
    stock.acucar.atual = 10  # dá para 2 porções, não para 3
    repo.update_stock(stock)

    negado = client.post("/pedidos", json={"produtoId": 1, "acucar": 3})
    aceito = client.post("/pedidos", json={"produtoId": 1, "acucar": 2})

    assert negado.status_code == 409
    assert aceito.status_code == 201
    assert repo.get_stock().acucar.atual == 0


# ----------------------------------------------------------------------
# Serviço: sincronização do fim do preparo
# ----------------------------------------------------------------------
def test_sincronizar_nao_altera_maquina_pronta(tmp_path):
    restore_setup_data(tmp_path)
    repo = JsonCoffeeMachineRepository(tmp_path)

    estado = OrderService(repo).sincronizar_preparo()

    assert estado.estado == MachineStateEnum.PRONTA
    assert estado.contador_limpeza == 0


def test_sincronizar_mantem_preparo_antes_do_horario(tmp_path):
    restore_setup_data(tmp_path)
    repo = JsonCoffeeMachineRepository(tmp_path)
    futuro = datetime.now(timezone.utc) + timedelta(seconds=30)
    _definir_estado(repo, estado=MachineStateEnum.PREPARANDO, previsao_termino=futuro)

    estado = OrderService(repo).sincronizar_preparo()

    assert estado.estado == MachineStateEnum.PREPARANDO


def test_sincronizar_aceita_datas_sem_fuso(tmp_path):
    restore_setup_data(tmp_path)
    repo = JsonCoffeeMachineRepository(tmp_path)
    passado_sem_fuso = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=5)
    _definir_estado(
        repo, estado=MachineStateEnum.PREPARANDO, previsao_termino=passado_sem_fuso
    )
    repo.save_order(
        Order(
            produto_id=1,
            produto_nome="Café expresso",
            preco=Decimal("4.00"),
            previsao_termino=passado_sem_fuso,
        )
    )

    estado = OrderService(repo).sincronizar_preparo()

    assert estado.estado == MachineStateEnum.PRONTA
    assert estado.previsao_termino is None
    assert repo.get_order_by_id(1).status == OrderStatusEnum.CONCLUIDO
