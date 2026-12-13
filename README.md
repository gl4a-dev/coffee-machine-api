# coffee-machine-api
Projeto da Disciplina ACH2006 - Engenharia de Sistemas de Informação, ministrada na EACH-USP.

Aplicação de conhecimentos e técnicas de Engenharia de Software na construção de uma API REST que simule uma máquina de café, tendo seus requisitos bem definidos.

## Setup

### Ambiente Virtual
Crie e ative um ambiente virtual na raiz do projeto:

* Ubuntu
```bash
python3 -m venv .venv
source .venv/bin/activate
```

* PowerShell
```bash
python -m venv .venv
.venv/Scripts/activate
```

### Dependências
Instale as dependências e bibliotecas utilizadas no projeto.

```bash
pip install -r requirements.txt
```

### Executando a API
Inicie o servidor local com o Uvicorn a partir da raiz do projeto:

```bash
uvicorn app.api.main:app --reload
```

Com o servidor rodando, acesse a documentação interativa (Swagger UI) no navegador em:
http://127.0.0.1:8000/docs

### Persistência e reinício dos dados
Estoque, crédito, estado da máquina e pedidos ficam salvos em `app/data/*.json` e **sobrevivem a uma reinicialização da API**: ao iniciar, a API só cria os arquivos que ainda não existem.

Para voltar a máquina ao estado de fábrica (reservatórios cheios, crédito zerado e sem pedidos), rode a partir da raiz do projeto:

```bash
python -m app.data.setup
```

### Autenticação do Operador (RN11)
As rotas administrativas (`/operador/...`) exigem um token (HTTPBearer), obtido no login com usuário e senha fixos, configurados por variáveis de ambiente:

| Variável | Valor padrão (sem `.env`) |
|---|---|
| `OPERADOR_USUARIO` | `operador` |
| `OPERADOR_SENHA` | `senha-local` |
| `OPERADOR_KEY` (token devolvido no login) | `minha-chave-operador-123` |

Para usar outros valores, copie o arquivo `.env.example` para `.env` na raiz do projeto e altere-os (o `.env` não é versionado).

Para testar no Swagger UI:
1. Faça `POST /operador/login` com `{"usuario": "operador", "senha": "senha-local"}`;
2. Copie o token retornado, clique em **Authorize** no topo da página e cole o token.

### Testes Automatizados
Para executar toda a suíte de testes unitários e de integração com o pytest:

```bash
pytest
```

Para verificar a porcentagem de cobertura de código (meta mínima de 75% do projeto):

```bash
pytest --cov=app
```

## Endpoints

| Método | Rota | Descrição | Regras |
|---|---|---|---|
| GET | `/produtos` | Cardápio com preços, tempo de preparo e disponibilidade | RN10 |
| GET | `/status` | Estado da máquina e crédito atual | RN04 |
| POST | `/credito` | Insere moeda/nota (R$ 0,50 a R$ 20,00; teto de R$ 50,00) | RN01 |
| POST | `/troco` | Devolve todo o crédito restante | RN06 |
| POST | `/pedidos` | Cria um pedido (bebida + 0 a 3 porções de açúcar) | RN02, RN03, RN04 |
| GET | `/pedidos/{id}` | Consulta o pedido e a previsão de término | RN04 |
| POST | `/pedidos/{id}/cancelar` | Cancela um pedido em preparo e devolve o valor | RN05 |
| POST | `/operador/login` | Login do operador (retorna o token) | RN11 |
| GET | `/operador/estoque` | Níveis dos reservatórios | — |
| POST | `/operador/manutencao` | Entra ou sai do modo de manutenção | RN08 |
| POST | `/operador/estoque/reabastecer` | Repõe reservatórios (apenas em manutenção) | RN09 |
| POST | `/operador/limpeza` | Registra a limpeza e zera o contador | RN07 |
| PUT | `/operador/produtos/{id}/preco` | Altera o preço de uma bebida | RN10 |
| GET | `/operador/relatorio` | Vendas e faturamento por período | RN12 |

### Exemplo de fluxo
1. `POST /credito` com `{"valor": 10.00}`
2. `POST /pedidos` com `{"produtoId": 4, "acucar": 2}` → pedido `EM_PREPARO`, máquina `PREPARANDO`
3. Após o tempo de preparo, `GET /pedidos/1` → `CONCLUIDO`, máquina `PRONTA`
4. `POST /troco` → devolve o crédito restante

## Decisões técnicas
* **Arquitetura em camadas:** rotas (`app/api`), regras de negócio (`app/services`), modelos (`app/domain`) e persistência (`app/repositories`).
* **Padrão Repository:** os serviços dependem da abstração `BaseCoffeeRepository`; a implementação atual usa arquivos JSON, que pode ser trocada por um banco de dados sem alterar os serviços.
* **Persistência em JSON:** escolhida pelo escopo pequeno (uma máquina, um processo); a escrita é atômica (arquivo temporário + `os.replace`) e os dados sobrevivem a reinicializações.
* **Preparo sem timer:** o fim do preparo é calculado pelo horário previsto de término sempre que o estado é consultado (`OrderService.sincronizar_preparo()`).
* **Valores monetários com `Decimal`**, para evitar erros de arredondamento.
* **Erros de validação de formato** (campos ausentes ou de tipo errado) retornam **422**, padrão do FastAPI/Pydantic; erros de regra de negócio usam o formato `{"erro": "...", "mensagem": "..."}`.

