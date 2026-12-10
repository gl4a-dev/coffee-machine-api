from datetime import datetime, timezone
from decimal import Decimal
from fastapi import APIRouter, Depends, HTTPException, status

from app.api.deps import get_repository
from app.domain.models import CreateOrderRequest, MachineStateEnum, Order, OrderStatusEnum
from app.repositories.base_repository import BaseCoffeeRepository
from app.services.order_service import OrderService

router = APIRouter(prefix="/pedidos", tags=["Pedidos"])


def _normalizar_datetime(dt: datetime, agora: datetime) -> datetime:
    """Garante compatibilidade de timezone entre previsao_termino e o horário atual."""
    if dt.tzinfo is None and agora.tzinfo is not None:
        return dt.replace(tzinfo=agora.tzinfo)
    if dt.tzinfo is not None and agora.tzinfo is None:
        return dt.replace(tzinfo=None)
    return dt


def _avaliar_pedido(order: Order, repo: BaseCoffeeRepository, agora: datetime) -> tuple[OrderStatusEnum, datetime]:
    """
    Avalia o status atual do pedido com base em previsao_termino e no tempo de preparo
    da bebida, sem depender de timer em background (RN04).
    """
    previsao = _normalizar_datetime(order.previsao_termino, agora)

    # Se a bebida existir no catálogo, garante consistência caso previsao_termino tenha sido
    # calculada sem somar o tempo de preparo ou já tenha ultrapassado o horário previsto
    drink = repo.get_drink_by_id(order.produto_id)
    if drink is not None and drink.preparo < 0:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"erro": "TEMPO_PREPARO_INVALIDO", "mensagem": "Tempo de preparo da bebida inválido."},
        )

    if order.status == OrderStatusEnum.EM_PREPARO and agora >= previsao:
        return OrderStatusEnum.CONCLUIDO, previsao

    return order.status, previsao


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Criar pedido (bebida e porções de açúcar)",
)
def criar_pedido(
    request: CreateOrderRequest,
    repo: BaseCoffeeRepository = Depends(get_repository),
):
    """
    Cria um pedido de bebida com 0 a 3 porções de açúcar (5 g cada).

    Só é aceito com a máquina PRONTA, crédito suficiente e estoque de todos os
    ingredientes, do açúcar e de copo (RN02). O preço é debitado do crédito e os
    ingredientes saem do estoque (RN03). O pedido nasce EM_PREPARO e a máquina
    fica PREPARANDO até o horário previsto de término (RN04).

    Erros: 400 açúcar inválido, 404 bebida inexistente, 402 crédito insuficiente,
    409 máquina ocupada ou estoque insuficiente, 503 máquina em manutenção ou
    aguardando limpeza.
    """
    pedido, credito_restante = OrderService(repo).criar_pedido(
        request.produto_id, request.acucar
    )

    return {
        "id": pedido.id,
        "produto_id": pedido.produto_id,
        "produto_nome": pedido.produto_nome,
        "acucar": pedido.acucar,
        "preco": float(pedido.preco),
        "status": pedido.status.value,
        "credito_restante": float(credito_restante),
        "previsao_termino": pedido.previsao_termino.isoformat(),
    }


@router.get("/{pedido_id}", summary="Consultar pedido e previsão de término")
def consultar_pedido(
    pedido_id: int,
    repo: BaseCoffeeRepository = Depends(get_repository),
):
    # Conclui o preparo vencido e libera a máquina antes de consultar (RN04)
    OrderService(repo).sincronizar_preparo()
    order = repo.get_order_by_id(pedido_id)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"erro": "PEDIDO_NAO_ENCONTRADO", "mensagem": f"Pedido {pedido_id} não encontrado."},
        )

    agora = datetime.now(timezone.utc)
    status_atual, previsao = _avaliar_pedido(order, repo, agora)

    if order.status != status_atual:
        order_atualizado = order.model_copy(update={"status": status_atual})
        repo.update_order(pedido_id, order_atualizado)
        order = order_atualizado

    return {
        "id": order.id,
        "produto_id": order.produto_id,
        "produto_nome": order.produto_nome,
        "acucar": order.acucar,
        "preco": float(order.preco),
        "status": order.status.value,
        "previsao_termino": previsao.isoformat(),
    }


@router.post("/{pedido_id}/cancelar", summary="Cancelar pedido em preparo")
def cancelar_pedido(
    pedido_id: int,
    repo: BaseCoffeeRepository = Depends(get_repository),
):
    # Conclui o preparo vencido e libera a máquina antes de consultar (RN04)
    OrderService(repo).sincronizar_preparo()
    order = repo.get_order_by_id(pedido_id)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"erro": "PEDIDO_NAO_ENCONTRADO", "mensagem": f"Pedido {pedido_id} não encontrado."},
        )

    agora = datetime.now(timezone.utc)
    status_atual, _ = _avaliar_pedido(order, repo, agora)

    if status_atual != OrderStatusEnum.EM_PREPARO:
        if order.status != status_atual:
            repo.update_order(pedido_id, order.model_copy(update={"status": status_atual}))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "erro": "CANCELAMENTO_NAO_PERMITIDO",
                "mensagem": f"Apenas pedidos com status EM_PREPARO podem ser cancelados (status atual: {status_atual.value}).",
            },
        )

    # 1. Atualiza o status do pedido para CANCELADO
    pedido_cancelado = order.model_copy(update={"status": OrderStatusEnum.CANCELADO})
    repo.update_order(pedido_id, pedido_cancelado)

    # 2. Devolve o valor ao crédito (os ingredientes não retornam ao estoque - RN05)
    # e retorna a máquina para PRONTA
    state = repo.get_state()
    novo_credito = (Decimal(str(state.credito)) + Decimal(str(order.preco))).quantize(Decimal("0.01"))

    estado_atualizado = state.model_copy(
        update={
            "credito": novo_credito,
            "estado": MachineStateEnum.PRONTA,
            "previsao_termino": None,
        }
    )
    repo.update_state(estado_atualizado)

    return {
        "id": pedido_cancelado.id,
        "status": pedido_cancelado.status.value,
        "credito_devolvido": float(Decimal(str(order.preco)).quantize(Decimal("0.01"))),
        "credito_atual": float(estado_atualizado.credito),
        "estado_maquina": estado_atualizado.estado.value,
    }