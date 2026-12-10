"""
Testes de integração do fim do preparo (RN04) nas rotas que consultam o estado
da máquina, e do bloqueio de crédito fora do estado PRONTA (RN01).
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.api.deps import OPERADOR_KEY, get_repository
from app.api.main import app
from app.data.setup import restore_setup_data
from app.domain.models import MachineStateEnum, OrderStatusEnum
from app.repositories.json_repository import JsonCoffeeMachineRepository
from app.services.order_service import OrderService

HEADERS_OPERADOR = {"Authorization": f"Bearer {OPERADOR_KEY}"}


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
    repo.update_state(repo.get_state().model_copy(update=campos))


def _fazer_pedido(client, repo, credito="10.00"):
    """Insere crédito e faz um pedido de café expresso (id 1)."""
    _definir_estado(repo, credito=Decimal(credito))
    response = client.post("/pedidos", json={"produtoId": 1, "acucar": 0})
    assert response.status_code == 201
    return response.json()["id"]


def _vencer_preparo(repo):
    """Simula que o tempo de preparo já passou, sem esperar de verdade."""
    passado = datetime.now(timezone.utc) - timedelta(seconds=1)
    _definir_estado(repo, previsao_termino=passado)
    for pedido in repo.get_all_orders():
        if pedido.status == OrderStatusEnum.EM_PREPARO:
            pedido.previsao_termino = passado
            repo.update_order(pedido.id, pedido)


# ----------------------------------------------------------------------
# Fim do preparo: a máquina é liberada em qualquer consulta (RN04)
# ----------------------------------------------------------------------
def test_status_mostra_preparando_durante_o_preparo(client_e_repo):
    client, repo = client_e_repo
    _fazer_pedido(client, repo)

    response = client.get("/status")

    assert response.json()["estado"] == "PREPARANDO"


def test_status_libera_maquina_apos_fim_do_preparo(client_e_repo):
    client, repo = client_e_repo
    _fazer_pedido(client, repo)
    _vencer_preparo(repo)

    response = client.get("/status")

    assert response.json()["estado"] == "PRONTA"
    assert repo.get_state().contador_limpeza == 1


def test_consultar_pedido_concluido_libera_maquina(client_e_repo):
    client, repo = client_e_repo
    pedido_id = _fazer_pedido(client, repo)
    _vencer_preparo(repo)

    response = client.get(f"/pedidos/{pedido_id}")

    assert response.json()["status"] == "CONCLUIDO"
    assert repo.get_state().estado == MachineStateEnum.PRONTA


def test_cancelar_apos_fim_do_preparo_recusa_e_libera_maquina(client_e_repo):
    client, repo = client_e_repo
    pedido_id = _fazer_pedido(client, repo)
    _vencer_preparo(repo)

    response = client.post(f"/pedidos/{pedido_id}/cancelar")

    assert response.status_code == 400
    assert repo.get_state().estado == MachineStateEnum.PRONTA
    assert repo.get_order_by_id(pedido_id).status == OrderStatusEnum.CONCLUIDO


def test_operador_entra_em_manutencao_apos_fim_do_preparo(client_e_repo):
    client, repo = client_e_repo
    _fazer_pedido(client, repo)
    _vencer_preparo(repo)

    response = client.post(
        "/operador/manutencao", json={"ativar": True}, headers=HEADERS_OPERADOR
    )

    assert response.status_code == 200
    assert response.json()["estado"] == "MANUTENCAO"


def test_sincronizar_sem_previsao_mantem_estado(tmp_path):
    restore_setup_data(tmp_path)
    repo = JsonCoffeeMachineRepository(tmp_path)
    _definir_estado(repo, estado=MachineStateEnum.PREPARANDO, previsao_termino=None)

    estado = OrderService(repo).sincronizar_preparo()

    assert estado.estado == MachineStateEnum.PREPARANDO
    assert estado.contador_limpeza == 0


# ----------------------------------------------------------------------
# Crédito só com a máquina PRONTA (RN01)
# ----------------------------------------------------------------------
def test_credito_durante_preparo_retorna_409(client_e_repo):
    client, repo = client_e_repo
    _fazer_pedido(client, repo)  # crédito fica em R$ 6,00

    response = client.post("/credito", json={"valor": 5.00})

    assert response.status_code == 409
    assert response.json()["detail"]["erro"] == "MAQUINA_OCUPADA"
    assert repo.get_state().credito == Decimal("6.00")


@pytest.mark.parametrize(
    "estado", [MachineStateEnum.MANUTENCAO, MachineStateEnum.AGUARDANDO_LIMPEZA]
)
def test_credito_com_maquina_indisponivel_retorna_503(client_e_repo, estado):
    client, repo = client_e_repo
    _definir_estado(repo, estado=estado)

    response = client.post("/credito", json={"valor": 5.00})

    assert response.status_code == 503
    assert response.json()["detail"]["erro"] == "MAQUINA_INDISPONIVEL"
    assert repo.get_state().credito == Decimal("0.00")


def test_credito_aceito_apos_fim_do_preparo(client_e_repo):
    client, repo = client_e_repo
    _fazer_pedido(client, repo)
    _vencer_preparo(repo)

    response = client.post("/credito", json={"valor": 5.00})

    assert response.status_code == 200
    assert response.json()["credito"] == 11.0


def test_cancelamento_nunca_deixa_credito_acima_do_limite(client_e_repo):
    """Cenário que antes travava a API: completar o crédito durante o preparo e cancelar."""
    client, repo = client_e_repo
    pedido_id = _fazer_pedido(client, repo, credito="50.00")  # sobra R$ 46,00

    bloqueado = client.post("/credito", json={"valor": 2.00})
    cancelado = client.post(f"/pedidos/{pedido_id}/cancelar")
    status = client.get("/status")

    assert bloqueado.status_code == 409
    assert cancelado.status_code == 200
    assert status.status_code == 200
    assert status.json()["credito"] == 50.0
