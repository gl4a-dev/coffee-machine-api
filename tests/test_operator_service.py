from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from fastapi import HTTPException

from app.data.setup import restore_setup_data
from app.domain.models import MachineStateEnum, Order, OrderStatusEnum
from app.repositories.json_repository import JsonCoffeeMachineRepository
from app.services.operator_service import LIMITE_PREPAROS_LIMPEZA, OperatorService


@pytest.fixture
def repo(tmp_path):
    restore_setup_data(tmp_path)
    return JsonCoffeeMachineRepository(tmp_path)


@pytest.fixture
def service(repo):
    return OperatorService(repo)


def _definir_estado(repo, estado, contador=0):
    state = repo.get_state()
    state.estado = estado
    state.contador_limpeza = contador
    repo.update_state(state)


def _salvar_pedido(repo, produto_id, nome, preco, dia, status=OrderStatusEnum.CONCLUIDO):
    return repo.save_order(
        Order(
            produto_id=produto_id,
            produto_nome=nome,
            acucar=0,
            preco=Decimal(preco),
            status=status,
            previsao_termino=datetime(2026, 12, dia, 12, 0, tzinfo=timezone.utc),
        )
    )


def _erro_de(excecao: pytest.ExceptionInfo) -> str:
    return excecao.value.detail["erro"]


# --- Manutenção (RN08) ---------------------------------------------------

@pytest.mark.parametrize("estado", [MachineStateEnum.PRONTA, MachineStateEnum.AGUARDANDO_LIMPEZA])
def test_entrar_manutencao_permitido(service, repo, estado):
    _definir_estado(repo, estado)

    assert service.entrar_manutencao() == MachineStateEnum.MANUTENCAO
    assert repo.get_state().estado == MachineStateEnum.MANUTENCAO


@pytest.mark.parametrize("estado", [MachineStateEnum.PREPARANDO, MachineStateEnum.MANUTENCAO])
def test_entrar_manutencao_bloqueado(service, repo, estado):
    _definir_estado(repo, estado)

    with pytest.raises(HTTPException) as exc:
        service.entrar_manutencao()

    assert exc.value.status_code == 409
    assert _erro_de(exc) == "MANUTENCAO_NAO_PERMITIDA"
    assert repo.get_state().estado == estado


def test_sair_manutencao_volta_a_pronta(service, repo):
    _definir_estado(repo, MachineStateEnum.MANUTENCAO, contador=5)

    assert service.sair_manutencao() == MachineStateEnum.PRONTA
    assert repo.get_state().estado == MachineStateEnum.PRONTA


@pytest.mark.parametrize("contador", [LIMITE_PREPAROS_LIMPEZA, LIMITE_PREPAROS_LIMPEZA + 1])
def test_sair_manutencao_com_limpeza_pendente_volta_a_aguardando_limpeza(service, repo, contador):
    _definir_estado(repo, MachineStateEnum.MANUTENCAO, contador=contador)

    assert service.sair_manutencao() == MachineStateEnum.AGUARDANDO_LIMPEZA


def test_sair_manutencao_com_contador_logo_abaixo_do_limite_volta_a_pronta(service, repo):
    _definir_estado(repo, MachineStateEnum.MANUTENCAO, contador=LIMITE_PREPAROS_LIMPEZA - 1)

    assert service.sair_manutencao() == MachineStateEnum.PRONTA


def test_sair_manutencao_sem_estar_em_manutencao(service, repo):
    _definir_estado(repo, MachineStateEnum.PRONTA)

    with pytest.raises(HTTPException) as exc:
        service.sair_manutencao()

    assert exc.value.status_code == 409
    assert _erro_de(exc) == "FORA_DE_MANUTENCAO"


# --- Limpeza (RN07) ------------------------------------------------------

def test_registrar_limpeza_zera_contador(service, repo):
    _definir_estado(repo, MachineStateEnum.MANUTENCAO, contador=30)

    assert service.registrar_limpeza() == 0
    assert repo.get_state().contador_limpeza == 0
    assert repo.get_state().estado == MachineStateEnum.MANUTENCAO


def test_fluxo_limpeza_completo_libera_a_maquina(service, repo):
    _definir_estado(repo, MachineStateEnum.AGUARDANDO_LIMPEZA, contador=30)

    service.entrar_manutencao()
    service.registrar_limpeza()

    assert service.sair_manutencao() == MachineStateEnum.PRONTA


@pytest.mark.parametrize(
    "estado",
    [MachineStateEnum.PRONTA, MachineStateEnum.PREPARANDO, MachineStateEnum.AGUARDANDO_LIMPEZA],
)
def test_registrar_limpeza_fora_de_manutencao(service, repo, estado):
    _definir_estado(repo, estado, contador=30)

    with pytest.raises(HTTPException) as exc:
        service.registrar_limpeza()

    assert exc.value.status_code == 409
    assert _erro_de(exc) == "LIMPEZA_FORA_DE_MANUTENCAO"
    assert repo.get_state().contador_limpeza == 30


# --- Reabastecimento (RN09) ----------------------------------------------

def _consumir(repo, item, quantidade):
    stock = repo.get_stock()
    getattr(stock, item).atual -= quantidade
    repo.update_stock(stock)


def test_reabastecer_repoe_e_persiste(service, repo):
    _definir_estado(repo, MachineStateEnum.MANUTENCAO)
    _consumir(repo, "agua", 500)

    resultado = service.reabastecer("agua", 300)

    assert resultado == {"item": "agua", "atual": 1800, "capacidade": 2000, "nivelBaixo": False}
    assert repo.get_stock().agua.atual == 1800


def test_reabastecer_ate_exatamente_a_capacidade(service, repo):
    _definir_estado(repo, MachineStateEnum.MANUTENCAO)
    _consumir(repo, "copos", 20)

    assert service.reabastecer("copos", 20)["atual"] == 50


def test_reabastecer_informa_nivel_baixo_quando_continua_abaixo_do_alerta(service, repo):
    _definir_estado(repo, MachineStateEnum.MANUTENCAO)
    _consumir(repo, "leite", 900)  # sobra 100, alerta abaixo de 200

    resultado = service.reabastecer("leite", 50)

    assert resultado["atual"] == 150
    assert resultado["nivelBaixo"] is True


def test_reabastecer_acima_da_capacidade_retorna_422_sem_alterar_estoque(service, repo):
    _definir_estado(repo, MachineStateEnum.MANUTENCAO)
    _consumir(repo, "cafe", 50)

    with pytest.raises(HTTPException) as exc:
        service.reabastecer("cafe", 51)

    assert exc.value.status_code == 422
    assert _erro_de(exc) == "REABASTECIMENTO_ACIMA_DA_CAPACIDADE"
    assert repo.get_stock().cafe.atual == 450


@pytest.mark.parametrize(
    "estado",
    [MachineStateEnum.PRONTA, MachineStateEnum.PREPARANDO, MachineStateEnum.AGUARDANDO_LIMPEZA],
)
def test_reabastecer_fora_de_manutencao_retorna_409(service, repo, estado):
    _definir_estado(repo, estado)
    _consumir(repo, "agua", 500)

    with pytest.raises(HTTPException) as exc:
        service.reabastecer("agua", 100)

    assert exc.value.status_code == 409
    assert _erro_de(exc) == "REABASTECIMENTO_FORA_DE_MANUTENCAO"
    assert repo.get_stock().agua.atual == 1500


def test_reabastecer_item_inexistente(service, repo):
    _definir_estado(repo, MachineStateEnum.MANUTENCAO)

    with pytest.raises(HTTPException) as exc:
        service.reabastecer("cafeina", 10)

    assert exc.value.status_code == 400
    assert _erro_de(exc) == "ITEM_INVALIDO"


@pytest.mark.parametrize("quantidade", [0, -5, float("nan"), float("inf")])
def test_reabastecer_quantidade_invalida(service, repo, quantidade):
    _definir_estado(repo, MachineStateEnum.MANUTENCAO)

    with pytest.raises(HTTPException) as exc:
        service.reabastecer("agua", quantidade)

    assert exc.value.status_code == 400
    assert _erro_de(exc) == "QUANTIDADE_INVALIDA"


# --- Preço (RN10) --------------------------------------------------------

def test_alterar_preco_persiste(service, repo):
    assert service.alterar_preco(1, Decimal("4.75")) == Decimal("4.75")
    assert repo.get_drink_by_id(1).preco == Decimal("4.75")


def test_alterar_preco_aceita_menos_casas_decimais(service, repo):
    assert service.alterar_preco(2, Decimal("5")) == Decimal("5.00")
    assert repo.get_drink_by_id(2).preco == Decimal("5.00")


def test_alterar_preco_nao_altera_outras_bebidas(service, repo):
    service.alterar_preco(1, Decimal("9.99"))

    assert repo.get_drink_by_id(2).preco == Decimal("4.50")


def test_alterar_preco_bebida_inexistente(service):
    with pytest.raises(HTTPException) as exc:
        service.alterar_preco(99, Decimal("5.00"))

    assert exc.value.status_code == 404
    assert _erro_de(exc) == "BEBIDA_NAO_ENCONTRADA"


@pytest.mark.parametrize("preco", ["0", "0.00", "-1.50", "NaN", "Infinity"])
def test_alterar_preco_invalido(service, repo, preco):
    with pytest.raises(HTTPException) as exc:
        service.alterar_preco(1, Decimal(preco))

    assert exc.value.status_code == 400
    assert _erro_de(exc) == "PRECO_INVALIDO"
    assert repo.get_drink_by_id(1).preco == Decimal("4.00")


def test_alterar_preco_com_mais_de_duas_casas(service, repo):
    with pytest.raises(HTTPException) as exc:
        service.alterar_preco(1, Decimal("4.999"))

    assert exc.value.status_code == 400
    assert _erro_de(exc) == "PRECO_INVALIDO"
    assert repo.get_drink_by_id(1).preco == Decimal("4.00")


# --- Relatório (RN12) ----------------------------------------------------

def test_relatorio_sem_pedidos(service):
    assert service.gerar_relatorio() == {
        "periodo": {"inicio": None, "fim": None},
        "quantidade_total": 0,
        "faturamento_total": 0.0,
        "por_bebida": [],
    }


def test_relatorio_totais_e_por_bebida(service, repo):
    _salvar_pedido(repo, 1, "Café expresso", "4.00", dia=5)
    _salvar_pedido(repo, 1, "Café expresso", "4.00", dia=6, status=OrderStatusEnum.EM_PREPARO)
    _salvar_pedido(repo, 4, "Cappuccino", "6.50", dia=6)

    relatorio = service.gerar_relatorio()

    assert relatorio["quantidade_total"] == 3
    assert relatorio["faturamento_total"] == 14.5
    assert relatorio["por_bebida"] == [
        {"produto_id": 1, "produto_nome": "Café expresso", "quantidade": 2, "faturamento": 8.0},
        {"produto_id": 4, "produto_nome": "Cappuccino", "quantidade": 1, "faturamento": 6.5},
    ]


def test_relatorio_ignora_pedidos_cancelados(service, repo):
    _salvar_pedido(repo, 1, "Café expresso", "4.00", dia=5)
    _salvar_pedido(repo, 5, "Chocolate quente", "7.00", dia=5, status=OrderStatusEnum.CANCELADO)

    relatorio = service.gerar_relatorio()

    assert relatorio["quantidade_total"] == 1
    assert relatorio["faturamento_total"] == 4.0
    assert [b["produto_id"] for b in relatorio["por_bebida"]] == [1]


def test_relatorio_filtra_periodo_inclusivo(service, repo):
    _salvar_pedido(repo, 1, "Café expresso", "4.00", dia=4)
    _salvar_pedido(repo, 2, "Café longo", "4.50", dia=5)
    _salvar_pedido(repo, 3, "Café com leite", "6.00", dia=6)
    _salvar_pedido(repo, 4, "Cappuccino", "6.50", dia=7)

    relatorio = service.gerar_relatorio(date(2026, 12, 5), date(2026, 12, 6))

    assert relatorio["periodo"] == {"inicio": "2026-12-05", "fim": "2026-12-06"}
    assert [b["produto_id"] for b in relatorio["por_bebida"]] == [2, 3]
    assert relatorio["faturamento_total"] == 10.5


def test_relatorio_periodo_aberto_de_um_lado(service, repo):
    _salvar_pedido(repo, 1, "Café expresso", "4.00", dia=4)
    _salvar_pedido(repo, 2, "Café longo", "4.50", dia=8)

    so_inicio = service.gerar_relatorio(inicio=date(2026, 12, 5))
    so_fim = service.gerar_relatorio(fim=date(2026, 12, 5))

    assert [b["produto_id"] for b in so_inicio["por_bebida"]] == [2]
    assert [b["produto_id"] for b in so_fim["por_bebida"]] == [1]


def test_relatorio_periodo_invertido(service):
    with pytest.raises(HTTPException) as exc:
        service.gerar_relatorio(date(2026, 12, 6), date(2026, 12, 5))

    assert exc.value.status_code == 400
    assert _erro_de(exc) == "PERIODO_INVALIDO"
