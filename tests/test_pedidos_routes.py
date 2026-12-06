from datetime import datetime, timedelta, timezone
from decimal import Decimal
import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_repository
from app.api.main import app
from app.data.setup import restore_setup_data
from app.domain.models import MachineStateEnum, Order, OrderStatusEnum
from app.repositories.json_repository import JsonCoffeeMachineRepository


@pytest.fixture
def client_e_repo(tmp_path):
    """Cria um TestClient isolado com diretório temporário para os arquivos JSON."""
    restore_setup_data(tmp_path)
    repo = JsonCoffeeMachineRepository(tmp_path)

    app.dependency_overrides[get_repository] = lambda: repo

    with TestClient(app) as test_client:
        yield test_client, repo

    app.dependency_overrides.clear()


def _criar_pedido_no_repo(
    repo: JsonCoffeeMachineRepository,
    status: OrderStatusEnum = OrderStatusEnum.EM_PREPARO,
    delta_segundos: float = 120.0,
    preco: Decimal = Decimal("4.00"),
) -> Order:
    """Auxiliar para inserir um pedido diretamente no repositório de teste e retornar o objeto salvo (com ID gerado)."""
    pedido = Order(
        produto_id=1,
        produto_nome="Café expresso",
        acucar=1,
        preco=preco,
        status=status,
        previsao_termino=datetime.now(timezone.utc) + timedelta(seconds=delta_segundos),
    )
    return repo.save_order(pedido)


def test_consultar_pedido_inexistente_retorna_404(client_e_repo):
    client, _ = client_e_repo

    response = client.get("/pedidos/999")

    assert response.status_code == 404
    assert response.json()["detail"]["erro"] == "PEDIDO_NAO_ENCONTRADO"


def test_consultar_pedido_em_preparo(client_e_repo):
    client, repo = client_e_repo
    pedido_salvo = _criar_pedido_no_repo(repo, status=OrderStatusEnum.EM_PREPARO, delta_segundos=120.0)

    response = client.get(f"/pedidos/{pedido_salvo.id}")

    assert response.status_code == 200
    dados = response.json()
    assert dados["id"] == pedido_salvo.id
    assert dados["produto_nome"] == "Café expresso"
    assert dados["status"] == "EM_PREPARO"
    assert dados["previsao_termino"] is not None


def test_consultar_pedido_concluido_quando_prazo_expira(client_e_repo):
    client, repo = client_e_repo
    # previsao_termino no passado indica que o tempo de preparo já terminou (RN04)
    pedido_salvo = _criar_pedido_no_repo(repo, status=OrderStatusEnum.EM_PREPARO, delta_segundos=-10.0)

    response = client.get(f"/pedidos/{pedido_salvo.id}")

    assert response.status_code == 200
    dados = response.json()
    assert dados["status"] == "CONCLUIDO"
    assert repo.get_order_by_id(pedido_salvo.id).status == OrderStatusEnum.CONCLUIDO


def test_cancelar_pedido_em_preparo_devolve_credito_e_libera_maquina(client_e_repo):
    client, repo = client_e_repo
    pedido_salvo = _criar_pedido_no_repo(
        repo,
        status=OrderStatusEnum.EM_PREPARO,
        delta_segundos=60.0,
        preco=Decimal("4.00"),
    )

    # Simula máquina ocupada preparando o pedido e crédito inicial de R$ 2,00
    estado_ocupado = repo.get_state().model_copy(
        update={"estado": MachineStateEnum.PREPARANDO, "credito": Decimal("2.00")}
    )
    repo.update_state(estado_ocupado)
    estoque_antes = repo.get_stock().model_copy(deep=True)

    response = client.post(f"/pedidos/{pedido_salvo.id}/cancelar")

    assert response.status_code == 200
    dados = response.json()
    assert dados["status"] == "CANCELADO"
    assert dados["credito_devolvido"] == 4.0
    assert dados["credito_atual"] == 6.0
    assert dados["estado_maquina"] == "PRONTA"

    # Confirma persistência no repositório e que ingredientes não retornaram ao estoque (RN05)
    pedido_atual = repo.get_order_by_id(pedido_salvo.id)
    assert pedido_atual.status == OrderStatusEnum.CANCELADO

    estado_atual = repo.get_state()
    assert estado_atual.estado == MachineStateEnum.PRONTA
    assert estado_atual.credito == Decimal("6.00")
    assert repo.get_stock() == estoque_antes


def test_cancelar_pedido_nao_em_preparo_retorna_400(client_e_repo):
    client, repo = client_e_repo
    pedido_salvo = _criar_pedido_no_repo(repo, status=OrderStatusEnum.CONCLUIDO, delta_segundos=-30.0)

    response = client.post(f"/pedidos/{pedido_salvo.id}/cancelar")

    assert response.status_code == 400
    assert response.json()["detail"]["erro"] == "CANCELAMENTO_NAO_PERMITIDO"