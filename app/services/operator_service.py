import math
from datetime import date
from decimal import Decimal
from typing import Optional

from fastapi import HTTPException, status

from app.domain.models import MachineStateEnum, Order, OrderStatusEnum, Stock
from app.repositories.base_repository import BaseCoffeeRepository

LIMITE_PREPAROS_LIMPEZA = 30

_CENTAVO = Decimal("0.01")


def _erro(codigo_http: int, erro: str, mensagem: str) -> HTTPException:
    """Monta o erro padronizado {"erro": ..., "mensagem": ...} usado pela API."""
    return HTTPException(
        status_code=codigo_http,
        detail={"erro": erro, "mensagem": mensagem},
    )


def _data_no_periodo(dia: date, inicio: Optional[date], fim: Optional[date]) -> bool:
    """Indica se o dia está em [inicio, fim]; um limite None deixa aquele lado aberto."""
    if inicio is not None and dia < inicio:
        return False
    return fim is None or dia <= fim


def _validar_periodo(inicio: Optional[date], fim: Optional[date]) -> None:
    """Rejeita (400) um período em que a data inicial é posterior à final."""
    if inicio is not None and fim is not None and inicio > fim:
        raise _erro(
            status.HTTP_400_BAD_REQUEST,
            "PERIODO_INVALIDO",
            "A data inicial não pode ser posterior à data final.",
        )


def _somar_venda(por_bebida: dict[int, dict], pedido: Order) -> None:
    """Soma uma venda na linha da bebida correspondente, criando a linha se preciso."""
    linha = por_bebida.setdefault(
        pedido.produto_id,
        {
            "produto_id": pedido.produto_id,
            "produto_nome": pedido.produto_nome,
            "quantidade": 0,
            "faturamento": Decimal("0.00"),
        },
    )
    linha["quantidade"] += 1
    linha["faturamento"] += pedido.preco


class OperatorService:
    """Regras de negócio das operações do operador (RN07 a RN10 e RN12)."""

    def __init__(self, repo: BaseCoffeeRepository):
        self.repo = repo

    # ------------------------------------------------------------------
    # Manutenção e limpeza (RN07 e RN08)
    # ------------------------------------------------------------------
    def entrar_manutencao(self) -> MachineStateEnum:
        """Coloca a máquina em MANUTENCAO; só é permitido em PRONTA ou AGUARDANDO_LIMPEZA."""
        state = self.repo.get_state()

        if state.estado not in (
            MachineStateEnum.PRONTA,
            MachineStateEnum.AGUARDANDO_LIMPEZA,
        ):
            raise _erro(
                status.HTTP_409_CONFLICT,
                "MANUTENCAO_NAO_PERMITIDA",
                f"Só é possível entrar em manutenção com a máquina PRONTA ou "
                f"AGUARDANDO_LIMPEZA (estado atual: {state.estado.value}).",
            )

        state.estado = MachineStateEnum.MANUTENCAO
        self.repo.update_state(state)
        return state.estado

    def sair_manutencao(self) -> MachineStateEnum:
        """
        Tira a máquina de MANUTENCAO. Volta a PRONTA, ou a AGUARDANDO_LIMPEZA
        se a limpeza ainda estiver pendente (contador no limite).
        """
        state = self.repo.get_state()

        if state.estado != MachineStateEnum.MANUTENCAO:
            raise _erro(
                status.HTTP_409_CONFLICT,
                "FORA_DE_MANUTENCAO",
                f"A máquina não está em manutenção (estado atual: {state.estado.value}).",
            )

        if state.contador_limpeza >= LIMITE_PREPAROS_LIMPEZA:
            state.estado = MachineStateEnum.AGUARDANDO_LIMPEZA
        else:
            state.estado = MachineStateEnum.PRONTA

        self.repo.update_state(state)
        return state.estado

    def registrar_limpeza(self) -> int:
        """Registra a limpeza, zerando o contador de preparos. Só em MANUTENCAO."""
        state = self.repo.get_state()

        if state.estado != MachineStateEnum.MANUTENCAO:
            raise _erro(
                status.HTTP_409_CONFLICT,
                "LIMPEZA_FORA_DE_MANUTENCAO",
                "A limpeza só pode ser registrada com a máquina em MANUTENCAO.",
            )

        state.contador_limpeza = 0
        self.repo.update_state(state)
        return state.contador_limpeza

    # ------------------------------------------------------------------
    # Reabastecimento (RN09)
    # ------------------------------------------------------------------
    def reabastecer(self, item: str, quantidade: float) -> dict:
        """
        Repõe um reservatório. Exige MANUTENCAO e não permite ultrapassar
        a capacidade máxima. Retorna os níveis do item após a reposição.
        """
        itens_validos = list(Stock.model_fields.keys())
        if item not in itens_validos:
            raise _erro(
                status.HTTP_400_BAD_REQUEST,
                "ITEM_INVALIDO",
                f"Item '{item}' inexistente. Itens válidos: {', '.join(itens_validos)}.",
            )

        if not math.isfinite(quantidade) or quantidade <= 0:
            raise _erro(
                status.HTTP_400_BAD_REQUEST,
                "QUANTIDADE_INVALIDA",
                "A quantidade a repor deve ser um número maior que zero.",
            )

        state = self.repo.get_state()
        if state.estado != MachineStateEnum.MANUTENCAO:
            raise _erro(
                status.HTTP_409_CONFLICT,
                "REABASTECIMENTO_FORA_DE_MANUTENCAO",
                "O reabastecimento só é permitido com a máquina em MANUTENCAO.",
            )

        stock = self.repo.get_stock()
        reservatorio = getattr(stock, item)
        novo_nivel = reservatorio.atual + quantidade

        if novo_nivel > reservatorio.capacidade:
            espaco = reservatorio.capacidade - reservatorio.atual
            raise _erro(
                422,
                "REABASTECIMENTO_ACIMA_DA_CAPACIDADE",
                f"Reposição de {quantidade:g} excede a capacidade de "
                f"{reservatorio.capacidade:g} do reservatório '{item}' "
                f"(espaço disponível: {espaco:g}).",
            )

        reservatorio.atual = novo_nivel
        self.repo.update_stock(stock)

        return {
            "item": item,
            "atual": reservatorio.atual,
            "capacidade": reservatorio.capacidade,
            "nivelBaixo": reservatorio.atual < reservatorio.nivel_baixo,
        }

    # ------------------------------------------------------------------
    # Preço (RN10)
    # ------------------------------------------------------------------
    def alterar_preco(self, drink_id: int, novo_preco: Decimal) -> Decimal:
        """Altera o preço de uma bebida (maior que zero, no máximo 2 casas decimais)."""
        drink = self.repo.get_drink_by_id(drink_id)
        if drink is None:
            raise _erro(
                status.HTTP_404_NOT_FOUND,
                "BEBIDA_NAO_ENCONTRADA",
                f"Bebida {drink_id} não encontrada.",
            )

        if not novo_preco.is_finite() or novo_preco <= 0:
            raise _erro(
                status.HTTP_400_BAD_REQUEST,
                "PRECO_INVALIDO",
                "O preço deve ser maior que zero.",
            )

        if novo_preco != novo_preco.quantize(_CENTAVO):
            raise _erro(
                status.HTTP_400_BAD_REQUEST,
                "PRECO_INVALIDO",
                "O preço deve ter no máximo 2 casas decimais.",
            )

        preco = novo_preco.quantize(_CENTAVO)
        self.repo.update_drink_price(drink_id, preco)
        return preco

    # ------------------------------------------------------------------
    # Relatório (RN12)
    # ------------------------------------------------------------------
    def gerar_relatorio(
        self, inicio: Optional[date] = None, fim: Optional[date] = None
    ) -> dict:
        """
        Soma quantidade vendida e faturamento (total e por bebida) no período
        [inicio, fim], inclusivo e em datas. Pedidos CANCELADOS não entram.

        O pedido não guarda a data de criação, então o período é avaliado
        sobre a data de previsao_termino (criação + tempo de preparo).
        """
        _validar_periodo(inicio, fim)

        por_bebida: dict[int, dict] = {}
        for pedido in self.repo.get_all_orders():
            if pedido.status == OrderStatusEnum.CANCELADO:
                continue
            if not _data_no_periodo(pedido.previsao_termino.date(), inicio, fim):
                continue
            _somar_venda(por_bebida, pedido)

        linhas = sorted(por_bebida.values(), key=lambda item: item["produto_id"])
        faturamento_total = sum((item["faturamento"] for item in linhas), Decimal("0.00"))

        return {
            "periodo": {
                "inicio": inicio.isoformat() if inicio else None,
                "fim": fim.isoformat() if fim else None,
            },
            "quantidade_total": sum(item["quantidade"] for item in linhas),
            "faturamento_total": float(faturamento_total),
            "por_bebida": [
                {**item, "faturamento": float(item["faturamento"])} for item in linhas
            ],
        }
