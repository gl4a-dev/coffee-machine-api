from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Query

from app.repositories.base_repository import BaseCoffeeRepository
from app.api.deps import get_repository, verify_operator_key
from app.domain.models import (
    MaintenanceRequest,
    OperatorLoginRequest,
    PriceUpdateRequest,
    RestockRequest,
)
from app.services.auth_service import AuthService
from app.services.operator_service import OperatorService
from app.services.order_service import OrderService

router = APIRouter()


@router.post("/login", summary="Autenticar operador")
def login(request: OperatorLoginRequest):
    """
    Valida as credenciais do operador configuradas por variáveis de ambiente
    e retorna o token de autenticação.
    """
    service = AuthService()

    token = service.autenticar(
        request.usuario,
        request.senha
    )

    return {
        "mensagem": "Login realizado com sucesso.",
        "access_token": token,
        "token_type": "bearer"
    }


@router.get(
    "/estoque",
    summary="Consulta de reservatórios (Protegido)",
    dependencies=[Depends(verify_operator_key)]
)
def consultar_estoque(repo: BaseCoffeeRepository = Depends(get_repository)):
    """
    Retorna os níveis atuais de cada reservatório e se há alerta de nível baixo.
    Exige que o operador clique no botão 'Authorize' no topo do Swagger
    e informe a OPERADOR_KEY (RN11).
    """
    stock = repo.get_stock()

    reservatorios = []
    stock_dict = stock.model_dump()
    for item_nome, dados in stock_dict.items():
        reservatorios.append({
            "item": item_nome,
            "atual": dados["atual"],
            "capacidade": dados["capacidade"],
            "nivelBaixo": dados["atual"] < dados["nivel_baixo"]
        })

    return {"reservatorios": reservatorios}


@router.post(
    "/estoque/reabastecer",
    summary="Reabastecer reservatório (Protegido)",
    dependencies=[Depends(verify_operator_key)]
)
def reabastecer_estoque(
    request: RestockRequest,
    repo: BaseCoffeeRepository = Depends(get_repository)
):
    """
    Repõe a quantidade informada de um reservatório (agua, cafe, leite, chocolate, acucar ou copos)
    e retorna o novo nível do item (RN09).

    Só é permitido com a máquina em MANUTENCAO (409 caso contrário). Retorna 400 para item
    inexistente ou quantidade menor ou igual a zero, e 422 se a reposição
    passar da capacidade máxima.
    """
    service = OperatorService(repo)

    reservatorio = service.reabastecer(request.item, request.quantidade)

    return {
        "mensagem": "Reservatório reabastecido com sucesso.",
        "reservatorio": reservatorio
    }


@router.put(
    "/produtos/{produto_id}/preco",
    summary="Alterar preço de uma bebida (Protegido)",
    dependencies=[Depends(verify_operator_key)]
)
def alterar_preco(
    produto_id: int,
    request: PriceUpdateRequest,
    repo: BaseCoffeeRepository = Depends(get_repository)
):
    """
    Altera o preço de uma bebida do cardápio e retorna o novo valor (RN10).

    O preço deve ser maior que zero e ter no máximo 2 casas decimais (400 caso contrário).
    Retorna 404 se a bebida não existir. Pedidos já feitos mantêm o preço pago.
    """
    service = OperatorService(repo)

    novo_preco = service.alterar_preco(produto_id, request.preco)

    return {
        "mensagem": "Preço atualizado com sucesso.",
        "produto_id": produto_id,
        "preco": float(novo_preco)
    }


@router.post(
    "/manutencao",
    summary="Entrar ou sair do modo de manutenção (Protegido)",
    dependencies=[Depends(verify_operator_key)]
)
def alternar_manutencao(
    request: MaintenanceRequest,
    repo: BaseCoffeeRepository = Depends(get_repository)
):
    """
    Com ativar=true coloca a máquina em MANUTENCAO; com ativar=false tira a máquina da manutenção.
    Retorna o novo estado da máquina (RN08).

    Entrar só é permitido com a máquina PRONTA ou AGUARDANDO_LIMPEZA. Ao sair, a máquina volta a
    PRONTA, ou a AGUARDANDO_LIMPEZA se a limpeza ainda estiver pendente.
    Estados incompatíveis retornam 409.
    """
    # Libera a máquina se o último preparo já terminou (RN04)
    OrderService(repo).sincronizar_preparo()
    service = OperatorService(repo)

    if request.ativar:
        novo_estado = service.entrar_manutencao()
        mensagem = "Máquina em manutenção."
    else:
        novo_estado = service.sair_manutencao()
        mensagem = "Máquina saiu da manutenção."

    return {
        "mensagem": mensagem,
        "estado": novo_estado.value
    }


@router.post(
    "/limpeza",
    summary="Registrar limpeza da máquina (Protegido)",
    dependencies=[Depends(verify_operator_key)]
)
def registrar_limpeza(repo: BaseCoffeeRepository = Depends(get_repository)):
    """
    Registra a limpeza da máquina, zerando o contador de preparos desde a última limpeza (RN07).

    Só é permitido com a máquina em MANUTENCAO (409 caso contrário). Depois de registrar a limpeza,
    saia da manutenção para a máquina voltar a PRONTA.
    """
    service = OperatorService(repo)

    contador = service.registrar_limpeza()

    return {
        "mensagem": "Limpeza registrada com sucesso.",
        "contador_limpeza": contador
    }


@router.get(
    "/relatorio",
    summary="Relatório de vendas e faturamento (Protegido)",
    dependencies=[Depends(verify_operator_key)]
)
def consultar_relatorio(
    inicio: Optional[date] = Query(
        None, description="Data inicial do período (AAAA-MM-DD), inclusiva."
    ),
    fim: Optional[date] = Query(
        None, description="Data final do período (AAAA-MM-DD), inclusiva."
    ),
    repo: BaseCoffeeRepository = Depends(get_repository)
):
    """
    Retorna a quantidade vendida e o faturamento, total e por bebida, dos pedidos do período (RN12).

    Pedidos CANCELADOS não entram. Sem 'inicio' e/ou 'fim' o período fica aberto naquele lado.
    A data do pedido considerada é a de previsao_termino. Retorna 400 se inicio for posterior a fim.
    """
    service = OperatorService(repo)

    return service.gerar_relatorio(inicio, fim)
