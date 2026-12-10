from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from fastapi import HTTPException, status

from app.domain.models import (
    Drink,
    MachineState,
    MachineStateEnum,
    Order,
    OrderStatusEnum,
    Stock,
)
from app.repositories.base_repository import BaseCoffeeRepository

GRAMAS_POR_PORCAO_ACUCAR = 5
ACUCAR_MIN = 0
ACUCAR_MAX = 3
LIMITE_PREPAROS_LIMPEZA = 30

_CENTAVO = Decimal("0.01")


def _erro(codigo_http: int, erro: str, mensagem: str) -> HTTPException:
    """Monta o erro padronizado {"erro": ..., "mensagem": ...} usado pela API."""
    return HTTPException(
        status_code=codigo_http,
        detail={"erro": erro, "mensagem": mensagem},
    )


def _formatar_reais(valor: Decimal) -> str:
    """Formata um valor no padrão brasileiro, por exemplo R$ 3,50."""
    return f"R$ {valor.quantize(_CENTAVO):.2f}".replace(".", ",")


def _como_utc(dt: datetime) -> datetime:
    """Trata datas sem fuso como UTC, para poder compará-las com o horário atual."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _consumo_da_receita(drink: Drink, porcoes_acucar: int) -> dict[str, float]:
    """Quantidade de cada reservatório que o pedido consome (RN02/RN03)."""
    return {
        "agua": drink.agua,
        "cafe": drink.cafe,
        "leite": drink.leite,
        "chocolate": drink.chocolate,
        "acucar": porcoes_acucar * GRAMAS_POR_PORCAO_ACUCAR,
        "copos": 1,
    }


class OrderService:
    """Regras de negócio da criação de pedidos (RN02, RN03 e RN04)."""

    def __init__(self, repo: BaseCoffeeRepository):
        self.repo = repo

    # ------------------------------------------------------------------
    # Fim do preparo calculado sem timer (RN04 e RN07)
    # ------------------------------------------------------------------
    def sincronizar_preparo(self, agora: Optional[datetime] = None) -> MachineState:
        """
        Se a máquina está PREPARANDO e o horário previsto de término já passou,
        conclui o preparo: os pedidos EM_PREPARO vencidos viram CONCLUIDO, o contador
        de limpeza sobe em 1 e a máquina volta a PRONTA, ou vai para
        AGUARDANDO_LIMPEZA ao atingir 30 preparos desde a última limpeza.

        Pode ser chamado por qualquer rota que dependa do estado da máquina.
        """
        agora = agora or datetime.now(timezone.utc)
        state = self.repo.get_state()

        if state.estado != MachineStateEnum.PREPARANDO:
            return state
        if state.previsao_termino is not None and agora < _como_utc(state.previsao_termino):
            return state

        for pedido in self.repo.get_all_orders():
            if (
                pedido.status == OrderStatusEnum.EM_PREPARO
                and agora >= _como_utc(pedido.previsao_termino)
            ):
                pedido.status = OrderStatusEnum.CONCLUIDO
                self.repo.update_order(pedido.id, pedido)

        state.contador_limpeza += 1
        state.estado = (
            MachineStateEnum.AGUARDANDO_LIMPEZA
            if state.contador_limpeza >= LIMITE_PREPAROS_LIMPEZA
            else MachineStateEnum.PRONTA
        )
        state.previsao_termino = None
        self.repo.update_state(state)
        return state

    # ------------------------------------------------------------------
    # Criação do pedido
    # ------------------------------------------------------------------
    def criar_pedido(self, produto_id: int, acucar: int) -> tuple[Order, Decimal]:
        """
        Cria um pedido e devolve (pedido, crédito restante).

        Validações, na ordem (RN02):
          400 açúcar fora de 0 a 3 | 404 bebida inexistente |
          503 máquina em manutenção ou aguardando limpeza | 409 máquina preparando |
          402 crédito insuficiente | 409 estoque ou copo insuficiente.
        Depois debita o preço do crédito e desconta o estoque (RN03), e o pedido
        nasce EM_PREPARO com a máquina em PREPARANDO (RN04).
        """
        if not ACUCAR_MIN <= acucar <= ACUCAR_MAX:
            raise _erro(
                status.HTTP_400_BAD_REQUEST,
                "ACUCAR_INVALIDO",
                f"A quantidade de açúcar deve ser de {ACUCAR_MIN} a {ACUCAR_MAX} porções.",
            )

        drink = self.repo.get_drink_by_id(produto_id)
        if drink is None:
            raise _erro(
                status.HTTP_404_NOT_FOUND,
                "BEBIDA_NAO_ENCONTRADA",
                f"Bebida {produto_id} não encontrada.",
            )

        agora = datetime.now(timezone.utc)
        state = self.sincronizar_preparo(agora)
        self._validar_estado_maquina(state)
        self._validar_credito(state, drink)

        stock = self.repo.get_stock()
        consumo = _consumo_da_receita(drink, acucar)
        self._validar_estoque(stock, consumo)

        # RN03: desconta o estoque e debita o crédito
        for item, quantidade in consumo.items():
            getattr(stock, item).atual -= quantidade
        self.repo.update_stock(stock)

        previsao = agora + timedelta(seconds=drink.preparo)
        pedido = self.repo.save_order(
            Order(
                produto_id=drink.id,
                produto_nome=drink.nome,
                acucar=acucar,
                preco=drink.preco.quantize(_CENTAVO),
                status=OrderStatusEnum.EM_PREPARO,
                previsao_termino=previsao,
            )
        )

        # RN04: a máquina fica PREPARANDO até o horário previsto
        state.credito = (state.credito - drink.preco).quantize(_CENTAVO)
        state.estado = MachineStateEnum.PREPARANDO
        state.previsao_termino = previsao
        self.repo.update_state(state)

        return pedido, state.credito

    # ------------------------------------------------------------------
    # Validações (RN02)
    # ------------------------------------------------------------------
    @staticmethod
    def _validar_estado_maquina(state: MachineState) -> None:
        if state.estado in (
            MachineStateEnum.MANUTENCAO,
            MachineStateEnum.AGUARDANDO_LIMPEZA,
        ):
            raise _erro(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "MAQUINA_INDISPONIVEL",
                f"A máquina não está aceitando pedidos (estado atual: {state.estado.value}).",
            )
        if state.estado == MachineStateEnum.PREPARANDO:
            raise _erro(
                status.HTTP_409_CONFLICT,
                "MAQUINA_OCUPADA",
                "A máquina está preparando outra bebida.",
            )

    @staticmethod
    def _validar_credito(state: MachineState, drink: Drink) -> None:
        if state.credito < drink.preco:
            raise _erro(
                status.HTTP_402_PAYMENT_REQUIRED,
                "CREDITO_INSUFICIENTE",
                f"Crédito de {_formatar_reais(state.credito)} não cobre o preço de "
                f"{_formatar_reais(drink.preco)}.",
            )

    @staticmethod
    def _validar_estoque(stock: Stock, consumo: dict[str, float]) -> None:
        faltando = [
            item
            for item, quantidade in consumo.items()
            if getattr(stock, item).atual < quantidade
        ]
        if faltando:
            raise _erro(
                status.HTTP_409_CONFLICT,
                "ESTOQUE_INSUFICIENTE",
                f"Estoque insuficiente para preparar a bebida: {', '.join(faltando)}.",
            )
