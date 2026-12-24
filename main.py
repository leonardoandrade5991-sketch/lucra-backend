import asyncio
from time import monotonic
from fastapi.responses import JSONResponse
import os
import re
import secrets
from calendar import monthrange
from datetime import date
from decimal import Decimal, InvalidOperation

import httpx
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from supabase import create_client

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_PUBLISHABLE_KEY = os.environ["SUPABASE_PUBLISHABLE_KEY"]
supabase = create_client(
    SUPABASE_URL,
    os.environ["SUPABASE_SECRET_KEY"]
)

NUVEMSHOP_CLIENT_ID = os.environ["NUVEMSHOP_CLIENT_ID"]
NUVEMSHOP_CLIENT_SECRET = os.environ["NUVEMSHOP_CLIENT_SECRET"]

app = FastAPI(title="LUCRA API", version="0.9.0")
app.add_middleware(GZipMiddleware, minimum_size=2048, compresslevel=3)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://lucra-frontend.onrender.com"],
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["Authorization", "Content-Type"],
)


def numero(valor):
    try:
        return Decimal(str(valor if valor is not None else "0"))
    except (ValueError, TypeError, InvalidOperation):
        return Decimal("0")


def dinheiro(valor):
    return float(round(numero(valor), 2))


def verificar_chave(chave):
    segredo = os.environ.get("LUCRA_INSTALL_SECRET", "")
    if not segredo or not secrets.compare_digest(chave, segredo):
        raise HTTPException(403, "Acesso nao autorizado")


def obter_integracao(store_id):
    try:
        resposta = (
            supabase.table("nuvemshop_integracoes")
            .select("store_id, access_token")
            .eq("store_id", int(store_id))
            .limit(1)
            .execute()
        )
    except Exception:
        raise HTTPException(503, "Falha ao consultar integracao")

    if not resposta.data:
        raise HTTPException(404, "Integracao nao encontrada")

    return resposta.data[0]


def loja_teste():
    return int(os.environ.get("LUCRA_TEST_STORE_ID", "8414927"))


async def usuario_autenticado(authorization):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Login necessario")

    token = authorization[7:].strip()

    if not token:
        raise HTTPException(401, "Token ausente")

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resposta = await client.get(
                f"{SUPABASE_URL}/auth/v1/user",
                headers={
                    "apikey": SUPABASE_PUBLISHABLE_KEY,
                    "Authorization": f"Bearer {token}"
                }
            )
    except httpx.RequestError:
        raise HTTPException(503, "Servico de autenticacao indisponivel")

    if resposta.status_code != 200:
        raise HTTPException(401, "Sessao invalida ou expirada")

    try:
        usuario = resposta.json()
    except ValueError:
        raise HTTPException(502, "Resposta de autenticacao invalida")

    if not usuario.get("id"):
        raise HTTPException(401, "Usuario nao identificado")

    return usuario["id"]


def lojas_do_usuario(usuario_id):
    try:
        vinculos = (
            supabase.table("usuarios_lojas")
            .select("loja_id, papel")
            .eq("usuario_id", usuario_id)
            .execute()
        ).data or []

        if not vinculos:
            return []

        ids = [v["loja_id"] for v in vinculos]

        lojas = (
            supabase.table("lojas")
            .select("id, nome, nuvemshop_store_id")
            .in_("id", ids)
            .execute()
        ).data or []

        papeis = {v["loja_id"]: v["papel"] for v in vinculos}

        return [
            {
                "id": loja["id"],
                "nome": loja["nome"],
                "nuvemshop_store_id": loja["nuvemshop_store_id"],
                "papel": papeis.get(loja["id"])
            }
            for loja in lojas
        ]
    except Exception:
        raise HTTPException(503, "Falha ao consultar permissoes")


async def consultar_pedidos(integracao, filtros=None):
    pedidos = []
    params = {"per_page": 200, **(filtros or {})}

    async with httpx.AsyncClient(timeout=30.0) as client:
        for pagina in range(1, 52):
            try:
                resposta = await client.get(
                    f"https://api.nuvemshop.com.br/v1/{integracao['store_id']}/orders",
                    headers={
                        "Authentication": f"bearer {integracao['access_token']}",
                        "User-Agent": "LUCRA (integracao de testes)"
                    },
                    params={**params, "page": pagina}
                )
            except httpx.RequestError:
                raise HTTPException(502, "Falha de comunicacao com a Nuvemshop")

            if resposta.status_code != 200:
                raise HTTPException(
                    502,
                    f"Erro ao consultar Nuvemshop: {resposta.status_code}"
                )

            try:
                lote = resposta.json()
            except ValueError:
                raise HTTPException(502, "Resposta invalida da Nuvemshop")

            if not isinstance(lote, list):
                raise HTTPException(502, "Formato inesperado de pedidos")

            pedidos.extend(lote)

            if len(lote) < 200:
                return pedidos

    raise HTTPException(503, "Limite de paginacao atingido")


def pedidos_validos(pedidos):
    return [
        p for p in pedidos
        if p.get("payment_status") in ("paid", "partially_refunded")
        and p.get("status") != "cancelled"
    ]


def nome_cliente(pedido):
    cliente = pedido.get("customer") or {}

    nome = pedido.get("contact_name") or cliente.get("name")

    if nome:
        return str(nome)

    nome = " ".join(
        str(cliente.get(c) or "").strip()
        for c in ("first_name", "last_name")
    ).strip()

    return nome or "Cliente nao informado"


def data_pedido(pedido):
    return pedido.get("created_at") or pedido.get("date_created") or ""


def pertence_ao_mes(pedido, mes):
    data = data_local_pedido(pedido)
    return (
        data is not None
        and data.strftime("%Y-%m") == mes
        and data.date() <= datetime.now(FUSO_BRASIL).date()
    )


def produto_formatado(produto):
    nome = produto.get("name")

    if isinstance(nome, dict):
        nome = nome.get("pt") or next(iter(nome.values()), "")

    return {
        "produto_id": produto.get("product_id"),
        "variante_id": produto.get("variant_id"),
        "nome": str(nome or "Produto"),
        "quantidade": int(produto.get("quantity") or 0),
        "preco_unitario": dinheiro(produto.get("price")),
        "sku": produto.get("sku")
    }


def pedido_formatado(pedido):
    receita = receita_confirmada(pedido)
    frete_estimado = decimal_opcional(pedido.get("shipping_cost_customer"))
    produtos = [
        produto_formatado(p)
        for p in (pedido.get("products") or [])
    ]

    return {
        "id": pedido.get("id"),
        "numero": pedido.get("number"),
        "cliente": nome_cliente(pedido),
        "data": data_pedido(pedido),
        "status_pagamento": pedido.get("payment_status"),
        "valor_pago": dinheiro(receita) if receita is not None else None,
        "frete_estimado_etiqueta": dinheiro(frete_estimado) if frete_estimado is not None else None,
        "frete_checkout": dinheiro(
            pedido.get("shipping_cost_customer")
        ),
        "desconto": dinheiro(pedido.get("discount")),
        "subtotal": dinheiro(pedido.get("subtotal")),
        "quantidade_itens": sum(
            p["quantidade"] for p in produtos
        ),
        "produtos": produtos,
        "custo_produtos": None,
        "taxas": None,
        "lucro_pedido": None,
        "lucro_status": "pendente_custos_e_taxas"
    }


def resumo_pedidos(pedidos, store_id, mes):
    pedidos = [
        pedido_formatado(p)
        for p in pedidos_validos(pedidos)
        if pertence_ao_mes(p, mes)
    ]

    pedidos.sort(
        key=lambda p: p["data"],
        reverse=True
    )

    quantidade = len(pedidos)

    total = sum(
        (numero(p["valor_pago"]) for p in pedidos),
        Decimal("0")
    )

    fretes = sum(
        (numero(p["frete_checkout"]) for p in pedidos),
        Decimal("0")
    )

    itens = sum(
        p["quantidade_itens"] for p in pedidos
    )

    return {
        "sistema": "LUCRA",
        "loja": store_id,
        "mes": mes,
        "quantidade_pedidos": quantidade,
        "faturamento": dinheiro(total),
        "ticket_medio": dinheiro(total / quantidade)
        if quantidade else 0,
        "itens_por_pedido": round(itens / quantidade, 2)
        if quantidade else 0,
        "frete_medio": dinheiro(fretes / quantidade)
        if quantidade else 0,
        "frete_total": dinheiro(fretes),
        "lucro_medio": None,
        "pedidos": pedidos,
        "aviso": "Custos e taxas ainda nao integrados."
    }


def validar_mes(mes):
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", mes):
        raise HTTPException(422, "Mes invalido. Use AAAA-MM")


@app.get("/")
def home():
    return {
        "sistema": "LUCRA",
        "status": "online",
        "versao": "0.9.0"
    }


@app.get("/healthz")
def health_check():
    return {"status": "ok"}


@app.get("/supabase/status")
def supabase_status():
    try:
        supabase.table("lojas").select("id").limit(1).execute()
        return {
            "sistema": "LUCRA",
            "banco": "Supabase",
            "conexao": "funcionando"
        }
    except Exception:
        raise HTTPException(503, "Falha na conexao com banco")


@app.get("/nuvemshop/status")
def nuvemshop_status():
    return {
        "sistema": "LUCRA",
        "integracao": "Nuvemshop",
        "callback": "configurado",
        "autenticacao": "habilitada_para_teste"
    }


@app.get("/nuvemshop/callback")
async def nuvemshop_callback(code: str):
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resposta = await client.post(
                "https://www.nuvemshop.com.br/apps/authorize/token",
                json={
                    "client_id": NUVEMSHOP_CLIENT_ID,
                    "client_secret": NUVEMSHOP_CLIENT_SECRET,
                    "grant_type": "authorization_code",
                    "code": code
                }
            )

        if resposta.status_code != 200:
            raise HTTPException(502, "Falha na autorizacao Nuvemshop")

        dados = resposta.json()
        token = dados.get("access_token")
        store_id = dados.get("user_id")

        if not token or not store_id:
            raise HTTPException(502, "Autorizacao incompleta")

        supabase.table("nuvemshop_integracoes").upsert(
            {
                "store_id": int(store_id),
                "access_token": token,
                "scope": str(dados.get("scope") or "")
            },
            on_conflict="store_id"
        ).execute()

        return {
            "sistema": "LUCRA",
            "integracao": "Nuvemshop",
            "status": "loja_conectada",
            "store_id": store_id
        }

    except HTTPException:
        raise
    except httpx.RequestError:
        raise HTTPException(502, "Falha de comunicacao")
    except Exception:
        raise HTTPException(503, "Falha ao concluir integracao")


# ROTAS ADMINISTRATIVAS ANTIGAS
# Exigem a chave privada de instalacao.


@app.get("/nuvemshop/teste-pedidos")
async def testar_pedidos(
    chave: str = Header(..., alias="X-Lucra-Install-Key")
):
    verificar_chave(chave)
    integracao = obter_integracao(loja_teste())
    pedidos = await consultar_pedidos(integracao)

    return {
        "sistema": "LUCRA",
        "loja": integracao["store_id"],
        "quantidade_retornada": min(len(pedidos), 5),
        "pedidos": [
            {
                "id": p.get("id"),
                "numero": p.get("number"),
                "total": p.get("total"),
                "status_pagamento": p.get("payment_status")
            }
            for p in pedidos[:5]
        ]
    }


@app.get("/dashboard/resumo")
async def dashboard_resumo(
    chave: str = Header(..., alias="X-Lucra-Install-Key")
):
    verificar_chave(chave)
    integracao = obter_integracao(loja_teste())
    pedidos = pedidos_validos(
        await consultar_pedidos(integracao)
    )

    faturamento = sum(
        (numero(p.get("total")) for p in pedidos),
        Decimal("0")
    )

    quantidade = len(pedidos)

    return {
        "sistema": "LUCRA",
        "loja": integracao["store_id"],
        "faturamento": dinheiro(faturamento),
        "pedidos_pagos": quantidade,
        "ticket_medio": dinheiro(faturamento / quantidade)
        if quantidade else 0,
        "moeda": "BRL"
    }


@app.get("/pedidos")
async def listar_pedidos_admin(
    mes: str = Query(...),
    chave: str = Header(..., alias="X-Lucra-Install-Key")
):
    verificar_chave(chave)
    validar_mes(mes)
    integracao = obter_integracao(loja_teste())

    return resumo_pedidos(
        await consultar_pedidos(integracao),
        integracao["store_id"],
        mes
    )


# NOVAS ROTAS COM AUTENTICACAO SUPABASE


@app.get("/minhas-lojas")
async def minhas_lojas(
    authorization: str = Header(default="")
):
    usuario_id = await usuario_autenticado(authorization)

    return {
        "sistema": "LUCRA",
        "lojas": lojas_do_usuario(usuario_id)
    }


def valor_transacao_brl(valor):
    if not isinstance(valor, dict) or valor.get("currency") != "BRL":
        return None
    return decimal_opcional(valor.get("value"))


def taxa_transacao_confirmada(pedido, transacao):
    informacoes = transacao.get("info") or {}
    metodo = transacao.get("payment_method") or {}
    manual = metodo.get("type") in ("manual", "custom", "internal") or (
        metodo.get("type") in ("cash", "other")
        and not transacao.get("payment_provider_id")
        and not informacoes.get("external_id")
    )
    manual_misto = (
        pedido.get("gateway") == "multiple"
        and metodo.get("type") == metodo.get("id") == "other"
        and not informacoes.get("external_id")
    )
    cobrancas = informacoes.get("merchant_charges")
    taxas = [valor_transacao_brl(c.get("amount")) for c in cobrancas] if isinstance(cobrancas, list) else []
    if any(taxa is None for taxa in taxas) or (not taxas and not (manual or manual_misto)):
        return None
    return sum(taxas, Decimal("0"))


def pagamento_confirmado(pedido):
    status = pedido.get("payment_status")
    if status not in ("paid", "partially_refunded") or pedido.get("status") == "cancelled":
        return None, None, "Pagamento não confirmado"

    transacoes = [
        t for t in pedido.get("transactions") or []
        if t.get("status") in ("paid", "partially_refunded", "refunded")
    ]
    informado = decimal_opcional(pedido.get("total_paid_by_customer"))
    if not transacoes:
        if status == "paid":
            gateway = pedido.get("gateway")
            if gateway == "not-provided" and informado is not None and informado > 0:
                return informado, Decimal("0"), None
            if gateway == "internal":
                total = informado if informado else decimal_opcional(pedido.get("total"))
                if total is not None:
                    return total, Decimal("0"), None
        return None, None, "Pagamento sem transação confirmada"

    capturas = Decimal("0")
    estornos = Decimal("0")
    taxas_totais = Decimal("0")
    faltam_taxas = False
    for transacao in transacoes:
        capturado = valor_transacao_brl(transacao.get("captured_amount"))
        estornado = valor_transacao_brl(transacao.get("refunded_amount"))
        if estornado is None and transacao.get("status") == "paid":
            estornado = Decimal("0")
        if capturado is None or estornado is None or estornado > capturado:
            return None, None, "Valor capturado ou estornado indisponível"
        capturas += capturado
        estornos += estornado

        taxa = taxa_transacao_confirmada(pedido, transacao)
        if taxa is None:
            faltam_taxas = True
        else:
            taxas_totais += taxa

    if status == "partially_refunded" and not estornos:
        return None, None, "Valor do estorno parcial indisponível"

    # O total confirmado pode incluir pagamentos manuais sem transação própria.
    recebido = (max(capturas, informado) if status == "paid" and informado is not None else capturas) - estornos
    if faltam_taxas:
        return recebido, None, "Taxas não informadas pelo gateway"
    return recebido, taxas_totais, None


def receita_confirmada(pedido):
    recebido, _, _ = pagamento_confirmado(pedido)
    if recebido is not None:
        return recebido
    if pedido.get("payment_status") == "partially_refunded":
        return None
    informado = decimal_opcional(pedido.get("total_paid_by_customer"))
    return informado if informado else decimal_opcional(pedido.get("total"))


def resultado_do_pedido(pedido, custos):
    recebido, taxas, motivo = pagamento_confirmado(pedido)
    if motivo:
        return None, motivo
    itens = pedido.get("products") or []
    if not itens:
        return None, "Pedido sem itens"

    recebido -= taxas
    for item in itens:
        custo = custos.get(item.get("variant_id"))
        quantidade = decimal_opcional(item.get("quantity"))
        if custo is None:
            return None, "Item sem custo cadastrado no catálogo"
        if quantidade is None:
            return None, "Quantidade do item indisponível"
        recebido -= custo * quantidade

    frete = decimal_opcional(pedido.get("shipping_cost_customer"))
    if frete is None:
        return None, "Frete do checkout indisponível"
    return recebido - frete, None



MEIOS_PAGAMENTO = {"pix":"Pix","credit_card":"Cartão de crédito","credit card":"Cartão de crédito","debit_card":"Cartão de débito","debit card":"Cartão de débito","boleto":"Boleto","wire_transfer":"Transferência","bank_debit":"Débito bancário","wallet":"Carteira digital","cash":"Dinheiro","ticket":"Pagamento em dinheiro","manual":"Manual","custom":"Personalizado","internal":"Interno","other":"Outros"}


def nome_meio_pagamento(valor):
    return MEIOS_PAGAMENTO.get(str(valor or "").strip().casefold(), "Não informado")


def metodo_pagamento(p):

    transacoes = [t for t in p.get("transactions") or [] if t.get("status") in ("paid","partially_refunded")]
    tipos = {nome_meio_pagamento((t.get("payment_method") or {}).get("type")) for t in transacoes}
    if len(tipos) > 1 or p.get("gateway") == "multiple":
        return "Múltiplas formas"
    if tipos and "Não informado" not in tipos:
        return next(iter(tipos))
    return nome_meio_pagamento((p.get("payment_details") or {}).get("method"))


def normalizar_regiao(v):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", str(v or "").strip().lower()) if not unicodedata.combining(c))


ESTADOS_ENTREGA = "AC:Acre|AL:Alagoas|AP:Amapá|AM:Amazonas|BA:Bahia|CE:Ceará|DF:Distrito Federal|ES:Espírito Santo|GO:Goiás|MA:Maranhão|MT:Mato Grosso|MS:Mato Grosso do Sul|MG:Minas Gerais|PA:Pará|PB:Paraíba|PR:Paraná|PE:Pernambuco|PI:Piauí|RJ:Rio de Janeiro|RN:Rio Grande do Norte|RS:Rio Grande do Sul|RO:Rondônia|RR:Roraima|SC:Santa Catarina|SP:São Paulo|SE:Sergipe|TO:Tocantins"
UFS_ENTREGA = {
    normalizar_regiao(chave): nome
    for estado in ESTADOS_ENTREGA.split("|")
    for uf, nome in [estado.split(":")]
    for chave in (uf, nome)
}


def destino_entrega(pedido):
    endereco = pedido.get("shipping_address") or {}
    estado = str(endereco.get("province") or "").strip()
    cidade = str(endereco.get("city") or "").strip()
    return UFS_ENTREGA.get(normalizar_regiao(estado), estado or "Não informado"), cidade


def analises_vendas(pedidos, custos):
    from collections import defaultdict

    normalizar = normalizar_regiao
    ufs = UFS_ENTREGA
    def grupo():
        return {"pedidos":0,"itens":0,"receita":Decimal(0),"receitas":0,"lucro":Decimal(0),"lucros":0,"frete":Decimal(0),"fretes":0,"taxas":Decimal(0),"taxas_count":0,"sem_frete":0,"primeira":None,"ultima":None}
    grupos = {k:defaultdict(grupo) for k in ("clientes","regioes","cidades","pagamentos","envios","parcelas")}
    produtos = {}
    sem_cliente = 0
    for p in pedidos:
        receita = receita_confirmada(p)
        lucro, _ = resultado_do_pedido(p, custos)
        _, taxa, _ = pagamento_confirmado(p)
        frete = decimal_opcional(p.get("shipping_cost_customer"))
        itens = sum(int(i.get("quantity") or 0) for i in p.get("products") or [])
        data = data_local_pedido(p)
        dia = data.date().isoformat() if data else None
        estado, cidade = destino_entrega(p)
        envio = str(p.get("shipping_option") or p.get("shipping") or "").strip()
        if not envio or normalizar(envio) in ("nao informado","no informado"):
            envio = "Retirada" if p.get("shipping_pickup_type") == "pickup" else "Não informado"
        cliente = p.get("customer") or {}
        identidade = cliente.get("id")
        email = str(cliente.get("email") or p.get("contact_email") or "").strip().lower()
        identidade = ("id:"+str(identidade)) if identidade else (("email:"+email) if email else None)
        pagamento = metodo_pagamento(p)
        chaves = {"regioes":estado,"cidades":(normalizar(cidade),estado),"pagamentos":pagamento,"envios":envio}
        if identidade:
            chaves["clientes"] = identidade
        else:
            sem_cliente += 1
        if pagamento == "Cartão de crédito":
            parcelas = (p.get("payment_details") or {}).get("installments")
            try:
                parcelas = int(parcelas)
                if parcelas < 1: parcelas = None
            except (ValueError, TypeError):
                parcelas = None
            chaves["parcelas"] = str(parcelas)+"x" if parcelas else "Não informado"
        for categoria, chave in chaves.items():
            g = grupos[categoria][chave]
            g["nome"] = nome_cliente(p) if categoria=="clientes" else (cidade+" · "+estado if categoria=="cidades" and cidade else ("Cidade não informada · "+estado if categoria=="cidades" else chave))
            g["pedidos"] += 1
            g["itens"] += itens
            if receita is not None:
                g["receita"] += receita
                g["receitas"] += 1
            if lucro is not None:
                g["lucro"] += lucro
                g["lucros"] += 1
            if frete is not None:
                g["frete"] += frete
                g["fretes"] += 1
                g["sem_frete"] += int(frete==0)
            if taxa is not None:
                g["taxas"] += taxa
                g["taxas_count"] += 1
            if dia:
                g["primeira"] = min(g["primeira"] or dia, dia)
                g["ultima"] = max(g["ultima"] or dia, dia)
        for i in p.get("products") or []:
            pid = i.get("product_id")
            nome_var = produto_formatado(i)["nome"]
            nome = i.get("name_without_variants") or re.sub(r"\s*\([^()]+\)\s*$", "", nome_var)
            if not pid:
                continue
            g = produtos.setdefault(pid, {"nome":str(nome),"itens":0,"valor_bruto":Decimal(0),"variantes":{}})
            q = int(i.get("quantity") or 0)
            valor = numero(i.get("price"))*q
            g["itens"] += q
            g["valor_bruto"] += valor
            v = g["variantes"].setdefault(str(i.get("variant_id") or nome_var), {"nome":nome_var,"itens":0,"valor_bruto":Decimal(0)})
            v["itens"] += q
            v["valor_bruto"] += valor

    def finalizar(g):
        n = g["pedidos"]
        return {**g, "receita":dinheiro(g["receita"]) if g["receitas"] else None,
                "lucro":dinheiro(g["lucro"]) if g["lucros"] else None,
                "frete":dinheiro(g["frete"]) if g["fretes"] else None,
                "taxas":dinheiro(g["taxas"]) if g["taxas_count"] else None,
                "ticket":dinheiro(g["receita"]/n) if g["receitas"]==n and n else None,
                "margem":round(float(g["lucro"]/g["receita"]*100),2) if g["lucros"]==n and g["receitas"]==n and g["receita"]>0 else None}
    resposta = {k:[finalizar(g) for g in v.values()] for k,v in grupos.items()}
    resposta["produtos"] = [{**g,"valor_bruto":dinheiro(g["valor_bruto"]),"variantes":[{**v,"valor_bruto":dinheiro(v["valor_bruto"])} for v in g["variantes"].values()]} for g in produtos.values()]
    resposta["estados_sem_pedidos"] = sorted(set(ufs.values()) - {g["nome"] for g in resposta["regioes"]})
    resposta["pedidos_sem_cliente"] = sem_cliente
    return resposta

async def resumo_resultado(integracao, pedidos, catalogo=None, catalogo_indisponivel=False, incluir_analises=False, detalhes=None):
    calculados = []
    pendencias = []
    custos = {}
    if pedidos:
        if catalogo is None:
            try:
                catalogo = await consultar_produtos(integracao)
            except HTTPException:
                catalogo = []
                catalogo_indisponivel = True
        custos = {
            v.get("id"): decimal_opcional(v.get("cost"))
            for produto in catalogo for v in produto.get("variants") or []
            if v.get("id") is not None
        }
    for pedido in pedidos:
        resultado, motivo = resultado_do_pedido(pedido, custos)
        if catalogo_indisponivel and motivo == "Item sem custo cadastrado no catálogo":
            motivo = "Catálogo de custos indisponível"
        if detalhes is not None:
            detalhes[pedido.get("id")] = (dinheiro(resultado) if resultado is not None else None, motivo)
        if resultado is not None:
            calculados.append(resultado)
        elif len(pendencias) < 10:
            pendencias.append({"numero": pedido.get("number"), "motivo": motivo})

    total = sum(calculados, Decimal("0"))
    quantidade = len(calculados)
    return {
        "lucro_estimado": dinheiro(total) if quantidade else None,
        "lucro_medio": dinheiro(total / quantidade) if quantidade else None,
        "frete_estimado_por_checkout": True,
        "pedidos_calculados": quantidade,
        "pedidos_pendentes": len(pedidos) - quantidade,
        "pendencias_resultado": pendencias,
        **({"analises": analises_vendas(pedidos, custos)} if incluir_analises else {})
    }


async def consultar_pedidos_com_pagamentos(integracao, filtros):
    parametros = {**filtros, "aggregates": "transactions"}
    parametros.pop("fields", None)
    try:
        return await consultar_pedidos(integracao, parametros)
    except HTTPException as erro:
        if erro.status_code != 502:
            raise
        return await consultar_pedidos(integracao, filtros)


def filtros_periodo_pedidos(inicio=None, fim=None):
    filtros = {"payment_status": "any"}
    # A margem cobre horários locais antes da seleção pelo fuso da loja.
    if inicio is not None:
        filtros["created_at_min"] = f"{inicio}T00:00:00+14:00"
    if fim is not None:
        filtros["created_at_max"] = f"{fim}T23:59:59.999999-14:00"
    return filtros


def quantidade_parcelas(*valores):
    for valor in valores:
        if isinstance(valor, dict):
            valor = valor.get("quantity")
        numero = str(valor or "").strip()
        if numero.isascii() and numero.isdecimal() and len(numero) <= 9:
            quantidade = int(numero)
            if quantidade > 0:
                return quantidade
    return None


def resumo_meios_pagamento(pedidos):
    zero = Decimal("0")
    grupos = {}
    bruto = taxas = liquido = estornado_total = zero
    faltam_valores = faltam_taxas = faltam_liquidos = 0

    for pedido in pedidos:
        recebido, taxa_pedido, _ = pagamento_confirmado(pedido)
        parcelas_pedido = (pedido.get("payment_details") or {}).get("installments")
        transacoes = [t for t in pedido.get("transactions") or []
                      if t.get("status") in ("paid", "partially_refunded", "refunded")]
        partes = []
        estorno_pedido = zero
        valor_atribuido = zero
        for transacao in transacoes:
            metodo = transacao.get("payment_method") or {}
            info = transacao.get("info") or {}
            nome = nome_meio_pagamento(metodo.get("type") or metodo.get("id"))
            if nome == "Outros" and pedido.get("gateway") == "multiple" and metodo.get("id") == "other" and not info.get("external_id"):
                nome = "Manual"
            captura = valor_transacao_brl(transacao.get("captured_amount"))
            estorno = valor_transacao_brl(transacao.get("refunded_amount"))
            if estorno is None and transacao.get("status") == "paid":
                estorno = zero
            valor = captura - estorno if captura is not None and estorno is not None and estorno <= captura else None
            parcelas = quantidade_parcelas(
                info.get("installments"), transacao.get("installments"),
                parcelas_pedido if len(transacoes) == 1 else None,
            )
            if valor is not None:
                valor_atribuido += valor
                estorno_pedido += estorno
            partes.append((nome, valor, taxa_transacao_confirmada(pedido, transacao), parcelas))
        if not partes:
            nome = metodo_pagamento(pedido)
            if nome == "Não informado" and pedido.get("gateway") in ("not-provided", "internal") and recebido is not None:
                nome = "Manual"
            partes.append((nome, recebido if recebido is not None else receita_confirmada(pedido), taxa_pedido, parcelas_pedido))
        elif recebido is not None and recebido > valor_atribuido:
            partes.append(("Não informado", recebido - valor_atribuido, None, None))

        if recebido is None:
            faltam_valores += 1
        else:
            bruto += recebido + estorno_pedido
            estornado_total += estorno_pedido
        conhecidas = [taxa for _, _, taxa, _ in partes if taxa is not None]
        taxas += sum(conhecidas, zero)
        faltam_taxas += int(taxa_pedido is None)
        if recebido is not None and taxa_pedido is not None:
            liquido += recebido - taxa_pedido
        else:
            faltam_liquidos += 1

        meios_do_pedido = set()
        parcelas_do_pedido = set()
        for nome, valor, taxa, parcelas in partes:
            grupo = grupos.setdefault(nome, {"nome": nome, "pedidos": 0, "recebido": zero, "taxas": zero,
                                             "valor_parcial": False, "taxas_parciais": False, "parcelas": {}})
            if nome not in meios_do_pedido:
                grupo["pedidos"] += 1
                meios_do_pedido.add(nome)
            if valor is None:
                grupo["valor_parcial"] = True
            else:
                grupo["recebido"] += valor
            if taxa is None:
                grupo["taxas_parciais"] = True
            else:
                grupo["taxas"] += taxa
            if nome == "Cartão de crédito":
                quantidade = quantidade_parcelas(parcelas)
                chave = f"{quantidade}x" if quantidade else "Não informado"
                if chave not in parcelas_do_pedido:
                    grupo["parcelas"][chave] = grupo["parcelas"].get(chave, 0) + 1
                    parcelas_do_pedido.add(chave)

    return {
        "pedidos": len(pedidos), "recebido": dinheiro(bruto), "estornos": dinheiro(estornado_total),
        "taxas": dinheiro(taxas), "liquido": dinheiro(liquido),
        "recebido_parcial": bool(faltam_valores), "taxas_parciais": bool(faltam_taxas),
        "liquido_parcial": bool(faltam_liquidos),
        "liquido_disponivel": len(pedidos) > faltam_liquidos or not pedidos,
        "meios": [{**grupo, "recebido": dinheiro(grupo["recebido"]), "taxas": dinheiro(grupo["taxas"])} for grupo in grupos.values()],
    }


@app.get("/me/pagamentos")
async def pagamentos_do_periodo(inicio: date, fim: date, authorization: str = Header(default="")):
    if inicio > fim:
        raise HTTPException(422, "Selecione um intervalo válido")
    integracao = await integracao_do_usuario(authorization, None)
    fim = min(fim, datetime.now(FUSO_BRASIL).date())
    pedidos = await consultar_pedidos_com_pagamentos(integracao, filtros_periodo_pedidos(inicio, fim)) if inicio <= fim else []
    selecionados = []
    for pedido in pedidos_validos(pedidos):
        data = data_local_pedido(pedido)
        if data is not None and inicio <= data.date() <= fim:
            selecionados.append(pedido)
    return resumo_meios_pagamento(selecionados)


@app.get("/me/regioes")
async def vendas_por_regiao(
    inicio: date,
    fim: date,
    authorization: str = Header(default="")
):
    if inicio > fim:
        raise HTTPException(422, "Selecione um intervalo válido")
    integracao = await integracao_do_usuario(authorization, None)
    fim = min(fim, datetime.now(FUSO_BRASIL).date())
    estados = {}

    def frete_medio(item):
        return dinheiro(item["frete"] / item["fretes"]) if item["fretes"] else None

    pedidos = await consultar_pedidos_com_pagamentos(integracao, filtros_periodo_pedidos(inicio, fim)) if inicio <= fim else []
    for pedido in pedidos_validos(pedidos):
        data = data_local_pedido(pedido)
        if data is None or not inicio <= data.date() <= fim:
            continue
        estado, cidade = destino_entrega(pedido)
        grupo = estados.setdefault(estado, {"nome": estado, "pedidos": 0, "receita": Decimal("0"), "parcial": False, "cidades": {},
                                            "envios": {}, "frete": Decimal("0"), "fretes": 0})
        municipio = grupo["cidades"].setdefault(normalizar_regiao(cidade), {
            "nome": cidade or "Cidade não informada", "pedidos": 0, "receita": Decimal("0"), "parcial": False,
        })
        modalidade = str(pedido.get("shipping_option") or pedido.get("shipping") or "").strip()
        chave_envio = normalizar_regiao(modalidade)
        retirada = pedido.get("shipping_pickup_type") == "pickup" or chave_envio.startswith(("retirada", "retirar"))
        if retirada:
            modalidade, chave_envio = "Retirada", "retirada"
        elif chave_envio in ("", "nao informado", "no informado"):
            modalidade, chave_envio = "Forma de envio não informada", ""
        envio = grupo["envios"].setdefault(chave_envio, {
            "nome": modalidade, "pedidos": 0, "frete": Decimal("0"), "fretes": 0,
        })
        envio["pedidos"] += 1
        frete = None if retirada else decimal_opcional(pedido.get("shipping_cost_customer"))
        if frete is not None:
            for item in (grupo, envio):
                item["frete"] += frete
                item["fretes"] += 1
        recebido = receita_confirmada(pedido)
        for item in (grupo, municipio):
            item["pedidos"] += 1
            if recebido is None:
                item["parcial"] = True
            else:
                item["receita"] += recebido
    return {"estados": [
        {
            "nome": grupo["nome"], "pedidos": grupo["pedidos"], "parcial": grupo["parcial"],
            "receita": dinheiro(grupo["receita"]), "frete_medio": frete_medio(grupo),
            "cidades": [
                {**cidade, "receita": dinheiro(cidade["receita"])} for cidade in grupo["cidades"].values()
            ],
            "envios": [
                {"nome": envio["nome"], "pedidos": envio["pedidos"], "frete_medio": frete_medio(envio)}
                for envio in grupo["envios"].values()
            ],
        }
        for grupo in estados.values()
    ]}


@app.get("/me/produtos/vendas")
async def vendas_por_produto(
    inicio: date = Query(default=None),
    fim: date = Query(default=None),
    authorization: str = Header(default="")
):
    if (inicio is None) != (fim is None) or (inicio is not None and inicio > fim):
        raise HTTPException(422, "Selecione um intervalo válido")
    integracao = await integracao_do_usuario(authorization, None)
    hoje = datetime.now(FUSO_BRASIL).date()
    ultimo_dia = min(fim, hoje) if fim else hoje
    vendas = {}
    if inicio is not None and inicio > ultimo_dia:
        return {"unidades": vendas}
    filtros = filtros_periodo_pedidos(inicio, ultimo_dia)
    for pedido in pedidos_validos(await consultar_pedidos(integracao, filtros)):
        data = data_local_pedido(pedido)
        if data is None or data.date() > ultimo_dia or (inicio and data.date() < inicio):
            continue
        for item in pedido.get("products") or []:
            produto_id = item.get("product_id")
            if produto_id is not None:
                chave = str(produto_id)
                vendas[chave] = vendas.get(chave, 0) + int(item.get("quantity") or 0)
    return {"unidades": vendas}


def resumo_dias_da_semana(pedidos, inicio, fim):
    datas = [data for pedido in pedidos_validos(pedidos)
             if (data := data_local_pedido(pedido)) is not None
             and data.date() <= fim and (inicio is None or data.date() >= inicio)]
    inicio = inicio or (min(datas).date() if datas else None)
    totais = [0] * 7
    dias = [0] * 7
    if inicio is not None and inicio <= fim:
        semanas, resto = divmod((fim - inicio).days + 1, 7)
        dias = [semanas] * 7
        for deslocamento in range(resto):
            dias[(inicio.weekday() + deslocamento) % 7] += 1
    horarios = [0] * 6
    for data in datas:
        totais[data.weekday()] += 1
        horarios[data.hour // 4] += 1
    return {
        "inicio": inicio,
        "fim": fim,
        "horarios": horarios,
        "dias": [{"pedidos": total, "ocorrencias": ocorrencias}
                 for total, ocorrencias in zip(totais, dias)],
    }


@app.get("/me/desempenho/dias-da-semana")
async def desempenho_dias_da_semana(
    mes: str = Query(default=None), authorization: str = Header(default="")
):
    integracao = await integracao_do_usuario(authorization, None)
    hoje = datetime.now(FUSO_BRASIL).date()
    inicio = None
    fim = hoje - timedelta(days=1)
    if mes is not None:
        validar_mes(mes)
        ano, numero_mes = map(int, mes.split("-"))
        if ano < 1:
            raise HTTPException(422, "Ano inválido")
        inicio = date(ano, numero_mes, 1)
        if inicio > hoje:
            raise HTTPException(422, "Selecione o mês atual ou um mês anterior")
        fim = min(fim, date(ano, numero_mes, monthrange(ano, numero_mes)[1]))
    pedidos = []
    if inicio is None or inicio <= fim:
        filtros = filtros_periodo_pedidos(inicio, fim)
        filtros["fields"] = "id,created_at,payment_status,status"
        pedidos = await consultar_pedidos(integracao, filtros)
    return resumo_dias_da_semana(pedidos, inicio, fim)


def resumo_frete_gratis(pedidos):
    quantidade = custos_informados = 0
    total = Decimal("0")
    for pedido in pedidos:
        tipo = pedido.get("shipping_pickup_type")
        modalidade = normalizar_regiao(str(pedido.get("shipping_option") or pedido.get("shipping") or ""))
        if tipo == "pickup" or modalidade.startswith(("retirada", "retirar")):
            continue
        if tipo != "ship" and modalidade in ("", "nao informado", "no informado"):
            continue
        if decimal_opcional(pedido.get("shipping_cost_customer")) != 0:
            continue
        quantidade += 1
        custo = decimal_opcional(pedido.get("shipping_cost_owner"))
        if custo is not None and custo.is_finite() and custo > 0:
            custos_informados += 1
            total += custo
    return {
        "pedidos": quantidade,
        "custos_informados": custos_informados,
        "custo_total": dinheiro(total) if custos_informados or not quantidade else None,
    }


@app.get("/me/pedidos")
async def meus_pedidos(
    mes: str = Query(default=None),
    inicio: date = Query(default=None),
    fim: date = Query(default=None),
    loja_id: str = Query(default=None),
    lista_completa: bool = Query(default=False),
    authorization: str = Header(default="")
):
    intervalo = inicio is not None or fim is not None
    if intervalo:
        if not lista_completa or inicio is None or fim is None or inicio > fim:
            raise HTTPException(422, "Selecione um intervalo válido")
        fim = min(fim, datetime.now(FUSO_BRASIL).date())
    else:
        if mes is None:
            raise HTTPException(422, "Informe o mês dos pedidos")
        validar_mes(mes)
        ano, mes_numero = map(int, mes.split("-"))
        if ano < 1:
            raise HTTPException(422, "Ano invalido")
        inicio = date(ano, mes_numero, 1)
        fim = min(date(ano, mes_numero, monthrange(ano, mes_numero)[1]), datetime.now(FUSO_BRASIL).date())

    integracao = await integracao_do_usuario(authorization, loja_id)
    pedidos = (await consultar_pedidos_com_pagamentos(integracao, filtros_periodo_pedidos(inicio, fim))
               if inicio <= fim else [])
    pedidos_do_periodo = []
    for pedido in pedidos:
        data = data_local_pedido(pedido)
        if data is not None and inicio <= data.date() <= fim:
            pedidos_do_periodo.append(pedido)
    resumo = {} if intervalo else resumo_pedidos(pedidos_do_periodo, integracao["store_id"], mes)
    selecionados = pedidos_validos(pedidos_do_periodo)
    detalhes = {} if lista_completa else None
    resumo.update(await resumo_resultado(integracao, selecionados, incluir_analises=not lista_completa, detalhes=detalhes))
    if lista_completa:
        resumo["frete_gratis"] = resumo_frete_gratis(selecionados)
        lista = []
        for pedido in (selecionados if intervalo else pedidos_do_periodo):
            item = pedido_formatado(pedido)
            resultado, motivo = detalhes.get(item["id"], (None, None))
            estorno = sum((valor_transacao_brl(t.get("refunded_amount")) or Decimal("0")
                           for t in pedido.get("transactions") or []), Decimal("0"))
            item.update(status_pedido=pedido.get("status"), forma_pagamento=metodo_pagamento(pedido),
                        valor_estornado=dinheiro(estorno) if estorno > 0 else None,
                        lucro_pedido=resultado, lucro_pendencia=motivo)
            lista.append(item)
        resumo["pedidos"] = sorted(lista, key=lambda item: item["data"], reverse=True)
    return resumo

consultas_clientes = {}


async def carregar_historico_clientes(integracao):
    historico = await asyncio.wait_for(montar_historico_clientes(integracao), timeout=240)
    return monotonic(), historico


@app.get("/me/clientes")
async def meus_clientes(
    loja_id: str = Query(default=None),
    acompanhamento: bool = Query(default=False),
    atualizar: bool = Query(default=False),
    authorization: str = Header(default="")
):
    integracao = await integracao_do_usuario(authorization, loja_id)
    chave = str(integracao["store_id"])
    consulta = consultas_clientes.get(chave)
    if consulta is not None and consulta.done():
        try:
            atualizado_em, _ = consulta.result()
        except Exception:
            consultas_clientes.pop(chave, None)
            if not atualizar:
                raise HTTPException(502, "Falha ao sincronizar o histórico de clientes")
            consulta = None
        else:
            if atualizar or monotonic() - atualizado_em >= 300:
                consulta = None
    if consulta is None:
        consulta = asyncio.create_task(carregar_historico_clientes(integracao))
        consulta.add_done_callback(lambda tarefa: tarefa.exception() if not tarefa.cancelled() else None)
        consultas_clientes[chave] = consulta
    if acompanhamento and not consulta.done():
        return JSONResponse({"sincronizando": True}, status_code=202,
                            headers={"Cache-Control": "no-store"})
    try:
        _, historico = await asyncio.shield(consulta)
    except Exception:
        raise HTTPException(502, "Falha ao sincronizar o histórico de clientes")
    return historico


async def montar_historico_clientes(integracao):
    pedidos = pedidos_validos(await consultar_pedidos_com_pagamentos(
        integracao, filtros_periodo_pedidos()
    ))
    detalhes = {}
    await resumo_resultado(integracao, pedidos, detalhes=detalhes)
    clientes = {}
    for pedido in sorted(pedidos, key=data_pedido, reverse=True):
        cliente_id = (pedido.get("customer") or {}).get("id") or pedido.get("customer_id")
        if not cliente_id:
            continue
        item = pedido_formatado(pedido)
        lucro, pendencia = detalhes.get(item["id"], (None, None))
        estorno = sum((valor_transacao_brl(t.get("refunded_amount")) or Decimal("0")
                       for t in pedido.get("transactions") or []), Decimal("0"))
        item.update(forma_pagamento=metodo_pagamento(pedido), lucro_pedido=lucro,
                    lucro_pendencia=pendencia, valor_estornado=dinheiro(estorno) if estorno > 0 else None)
        cliente = clientes.setdefault(str(cliente_id), {
            "id": str(cliente_id), "nome": item["cliente"], "ultima_compra": item["data"],
            "pedidos": [], "total": Decimal("0"), "total_parcial": False,
        })
        cliente["pedidos"].append(item)
        if item["valor_pago"] is None:
            cliente["total_parcial"] = True
        else:
            cliente["total"] += numero(item["valor_pago"])
    return {"clientes": [
        {**cliente, "total": dinheiro(cliente["total"])}
        for cliente in clientes.values()
    ]}


async def integracao_do_usuario(authorization, loja_id):
    usuario_id = await usuario_autenticado(authorization)
    lojas = lojas_do_usuario(usuario_id)

    if not lojas:
        raise HTTPException(
            403,
            "Nenhuma loja vinculada a sua conta"
        )

    if loja_id:
        autorizadas = [
            loja for loja in lojas
            if str(loja["id"]) == loja_id
        ]

        if not autorizadas:
            raise HTTPException(
                403,
                "Voce nao tem acesso a esta loja"
            )

        loja = autorizadas[0]

    else:
        if len(lojas) != 1:
            raise HTTPException(
                400,
                "Selecione uma loja usando loja_id"
            )

        loja = lojas[0]

    if not loja.get("nuvemshop_store_id"):
        raise HTTPException(
            404,
            "Loja sem identificador Nuvemshop"
        )

    return obter_integracao(
        loja["nuvemshop_store_id"]
    )



@app.get("/me/pedidos/{pedido_id}/pagamento")
async def pagamento_do_pedido(
    pedido_id: int,
    loja_id: str = Query(default=None),
    authorization: str = Header(default="")
):
    integracao = await integracao_do_usuario(authorization, loja_id)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resposta = await client.get(
                f"https://api.nuvemshop.com.br/v1/{integracao['store_id']}/orders/{pedido_id}",
                headers={
                    "Authentication": f"bearer {integracao['access_token']}",
                    "User-Agent": "LUCRA (integracao de testes)"
                },
                params={"aggregates": "transactions"}
            )
    except httpx.RequestError:
        raise HTTPException(502, "Falha ao consultar pagamento")
    if resposta.status_code == 404:
        raise HTTPException(404, "Pedido nao encontrado")
    if resposta.status_code != 200:
        raise HTTPException(502, f"Nuvemshop retornou HTTP {resposta.status_code}")
    try:
        pedido = resposta.json()
    except ValueError:
        raise HTTPException(502, "Resposta invalida da Nuvemshop")

    transacoes = []
    for transacao in pedido.get("transactions") or []:
        informacoes = transacao.get("info") or {}
        cobrancas = informacoes.get("merchant_charges")
        transacoes.append({
            "status": transacao.get("status"),
            "meio": (transacao.get("payment_method") or {}).get("type"),
            "capturado": transacao.get("captured_amount"),
            "estornado": transacao.get("refunded_amount"),
            "cobrancas_lojista": [
                {"tipo": cobranca.get("type"), "valor": cobranca.get("amount")}
                for cobranca in cobrancas
            ] if isinstance(cobrancas, list) else None
        })

    recebido, taxas, motivo = pagamento_confirmado(pedido)
    return {
        "recebido_confirmado": dinheiro(recebido) if recebido is not None else None,
        "taxas_confirmadas": dinheiro(taxas) if taxas is not None else None,
        "pendencia_pagamento": motivo,
        "desconto_pedido": pedido.get("discount"),
        "transacoes_disponiveis": isinstance(pedido.get("transactions"), list),
        "transacoes": transacoes
    }


# WEBHOOKS LGPD - MVP
import hashlib
import hmac
import json
from fastapi import Request


async def receber_lgpd(request, evento):
    corpo = await request.body()

    assinatura = request.headers.get(
        "x-linkedstore-hmac-sha256", ""
    )

    esperada = hmac.new(
        NUVEMSHOP_CLIENT_SECRET.encode(),
        corpo,
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(assinatura, esperada):
        raise HTTPException(401, "Assinatura invalida")

    try:
        dados = json.loads(corpo)
        store_id = int(dados["store_id"])

        if store_id <= 0:
            raise ValueError()

    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "Dados invalidos")

    identificador = hashlib.sha256(
        evento.encode() + b":" + corpo
    ).hexdigest()

    try:
        supabase.table("lgpd_solicitacoes").upsert(
            {
                "store_id": store_id,
                "evento": evento,
                "identificador_evento": identificador,
                "status": "pendente"
            },
            on_conflict="identificador_evento",
            ignore_duplicates=True
        ).execute()

    except Exception:
        raise HTTPException(
            503, "Falha ao registrar solicitacao"
        )

    return {"status": "recebido"}


@app.post("/webhooks/store/redact")
async def webhook_store_redact(request: Request):
    return await receber_lgpd(
        request, "store/redact"
    )


@app.post("/webhooks/customers/redact")
async def webhook_customers_redact(request: Request):
    return await receber_lgpd(
        request, "customers/redact"
    )


@app.post("/webhooks/customers/data_request")
async def webhook_customers_data_request(request: Request):
    return await receber_lgpd(
        request, "customers/data_request"
    )
    

# INTEGRACAO DE PRODUTOS E ESTOQUE


async def consultar_produtos(integracao):
    produtos = []

    async with httpx.AsyncClient(timeout=30.0) as client:
        for pagina in range(1, 101):
            try:
                resposta = await client.get(
                    f"https://api.nuvemshop.com.br/v1/{integracao['store_id']}/products",
                    headers={
                        "Authentication": f"bearer {integracao['access_token']}",
                        "User-Agent": "LUCRA (integracao de testes)"
                    },
                    params={
                        "per_page": 200,
                        "page": pagina
                    }
                )
            except httpx.RequestError:
                raise HTTPException(
                    502,
                    "Falha ao consultar produtos"
                )

            if resposta.status_code != 200:
                raise HTTPException(
                    502,
                    f"Erro ao consultar produtos: {resposta.status_code}"
                )

            try:
                lote = resposta.json()
            except ValueError:
                raise HTTPException(
                    502,
                    "Resposta invalida de produtos"
                )

            if not isinstance(lote, list):
                raise HTTPException(
                    502,
                    "Formato inesperado de produtos"
                )

            produtos.extend(lote)

            if len(lote) < 200:
                return produtos

    raise HTTPException(
        503,
        "Limite de paginacao de produtos atingido"
    )


def texto_produto(valor):
    if isinstance(valor, dict):
        return str(
            valor.get("pt")
            or next(iter(valor.values()), "")
        )

    return str(valor or "")


def decimal_opcional(valor):
    if valor is None or valor == "":
        return None

    try:
        resultado = Decimal(str(valor))

        if not resultado.is_finite() or resultado < 0:
            return None

        return resultado

    except (ValueError, TypeError, InvalidOperation):
        return None


def formatar_produto_catalogo(produto):
    variantes = []
    estoque_total = 0
    valor_estoque = Decimal("0")
    potencial_vendas = Decimal("0")
    sem_custo = False
    estoque_ilimitado = False
    estoque_desconhecido = False
    sem_preco = False

    for variante in produto.get("variants") or []:

        preco = decimal_opcional(
            variante.get("price")
        )

        promocional = decimal_opcional(
            variante.get("promotional_price")
        )

        custo = decimal_opcional(
            variante.get("cost")
        )

        preco_vigente = (
            promocional
            if promocional is not None
            and promocional > 0
            and (preco is None or promocional < preco)
            else preco
        )

        ilimitado = (
            variante.get("stock_management") is False
        )

        estoque = None

        if ilimitado:
            estoque_ilimitado = True
        else:
            quantidade = decimal_opcional(
                variante.get("stock")
            )

            if quantidade is not None:
                estoque = int(quantidade)
                estoque_total += estoque
            else:
                estoque_desconhecido = True

        if custo is None:
            sem_custo = True

        if preco_vigente is None:
            sem_preco = True

        if estoque is not None:

            if custo is not None:
                valor_estoque += estoque * custo

            if preco_vigente is not None:
                potencial_vendas += (
                    estoque * preco_vigente
                )

        variantes.append({
            "id": variante.get("id"),
            "sku": variante.get("sku"),
            "variacoes": [
                texto_produto(v)
                for v in variante.get("values") or []
            ],
            "estoque": estoque,
            "estoque_ilimitado": ilimitado,
            "preco": dinheiro(preco)
            if preco is not None else None,
            "preco_promocional": dinheiro(promocional)
            if promocional is not None else None,
            "preco_vigente": dinheiro(preco_vigente)
            if preco_vigente is not None else None,
            "custo": dinheiro(custo)
            if custo is not None else None,
            "custo_cadastrado": custo is not None
        })

    imagens = produto.get("images") or []

    imagem = (
        imagens[0].get("src")
        if imagens else None
    )

    if not variantes:
        estoque_desconhecido = True
        sem_custo = True
        sem_preco = True

    return {
        "id": produto.get("id"),
        "nome": texto_produto(produto.get("name")),
        "imagem": imagem,
        "publicado": produto.get("published"),
        "estoque_total": estoque_total,
        "estoque_ilimitado": estoque_ilimitado,
        "estoque_desconhecido": estoque_desconhecido,
        "valor_estoque": dinheiro(valor_estoque),
        "potencial_vendas": dinheiro(potencial_vendas),
        "sem_custo": sem_custo,
        "sem_preco": sem_preco,
        "variantes": variantes
    }


@app.get("/me/produtos")
async def meus_produtos(
    loja_id: str = Query(default=None),
    authorization: str = Header(default="")
):
    usuario_id = await usuario_autenticado(
        authorization
    )

    lojas = lojas_do_usuario(usuario_id)

    if not lojas:
        raise HTTPException(
            403,
            "Nenhuma loja vinculada a sua conta"
        )

    if loja_id:
        autorizadas = [
            loja for loja in lojas
            if str(loja["id"]) == loja_id
        ]

        if not autorizadas:
            raise HTTPException(
                403,
                "Voce nao tem acesso a esta loja"
            )

        loja = autorizadas[0]

    else:
        if len(lojas) != 1:
            raise HTTPException(
                400,
                "Selecione uma loja usando loja_id"
            )

        loja = lojas[0]

    if not loja.get("nuvemshop_store_id"):
        raise HTTPException(
            404,
            "Loja sem identificador Nuvemshop"
        )

    integracao = obter_integracao(
        loja["nuvemshop_store_id"]
    )

    catalogo = await consultar_produtos(integracao)

    produtos = [
        formatar_produto_catalogo(p)
        for p in catalogo
    ]

    produtos.sort(
        key=lambda p: p["nome"].lower()
    )

    sem_custo = sum(
        1 for p in produtos if p["sem_custo"]
    )

    ilimitados = sum(
        1 for p in produtos
        if p["estoque_ilimitado"]
    )

    desconhecidos = sum(
        1 for p in produtos
        if p["estoque_desconhecido"]
    )

    sem_preco = sum(
        1 for p in produtos if p["sem_preco"]
    )

    return {
        "sistema": "LUCRA",
        "loja": integracao["store_id"],
        "quantidade_produtos": len(produtos),
        "unidades_em_estoque": sum(
            p["estoque_total"] for p in produtos
        ),
        "valor_estoque": dinheiro(sum(
            numero(p["valor_estoque"])
            for p in produtos
        )),
        "potencial_vendas": dinheiro(sum(
            numero(p["potencial_vendas"])
            for p in produtos
        )),
        "produtos_sem_custo": sem_custo,
        "produtos_sem_preco": sem_preco,
        "produtos_estoque_ilimitado": ilimitados,
        "produtos_estoque_desconhecido": desconhecidos,
        "valor_estoque_parcial": bool(
            sem_custo or ilimitados or desconhecidos
        ),
        "potencial_vendas_parcial": bool(
            sem_preco or ilimitados or desconhecidos
        ),
        "produtos": produtos
    }
    

# DASHBOARD COM DADOS REAIS

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


FUSO_BRASIL = ZoneInfo("America/Sao_Paulo")


def data_local_pedido(pedido):
    valor = data_pedido(pedido)

    try:
        data = datetime.fromisoformat(
            valor.replace("Z", "+00:00")
        )

        if data.tzinfo is None:
            data = data.replace(tzinfo=FUSO_BRASIL)

        return data.astimezone(FUSO_BRASIL)

    except (ValueError, TypeError, AttributeError):
        return None


# Ranking por produto: catálogo identifica produto pai e variações.
def ranking_id(valor):
    return str(valor) if valor not in (None, "", 0, "0") else None


def indices_ranking(catalogo):
    produtos = {}
    variantes = {}
    for produto in catalogo:
        pid = ranking_id(produto.get("id"))
        if pid is None:
            continue
        produtos[pid] = produto
        for variante in produto.get("variants") or []:
            vid = ranking_id(variante.get("id"))
            if vid is not None:
                variantes[vid] = (pid, variante)
    return produtos, variantes


def nome_base_ranking(nome):
    # Só remove sufixos inequívocos de tamanho; preserva modelos e demais atributos.
    return re.sub(
        r"\s*\((?:PP|P|M|G|GG|XG|XGG|XS|S|L|XL|XXL|XXXL|\d{1,2})(?:\s*[,/]\s*(?:PP|P|M|G|GG|XG|XGG|XS|S|L|XL|XXL|XXXL|\d{1,2}))*\)\s*$",
        "", nome, flags=re.IGNORECASE
    ).strip() or nome


def acumular_ranking(ranking, item, produto, produtos, variantes):
    pid = ranking_id(produto["produto_id"])
    vid = ranking_id(produto["variante_id"])
    registro_variante = variantes.get(vid)
    # O ID da variante é único no catálogo e recupera o pai mesmo se o pedido não o informar.
    if registro_variante and (pid is None or pid not in produtos):
        pid = registro_variante[0]
    catalogado = produtos.get(pid) or {}
    nome_historico = produto["nome"]
    nome = texto_produto(catalogado.get("name")) or (
        nome_base_ranking(nome_historico) if pid else nome_historico
    )
    fotos = catalogado.get("images") or []
    imagem = fotos[0].get("src") if fotos else None
    chave = ("produto", pid) if pid else (
        ("variante_sem_pai", vid) if vid else ("nome_sem_id", nome_historico)
    )
    acumulado = ranking.setdefault(chave, {
        "produto_id": catalogado.get("id") if catalogado else pid,
        "nome": nome,
        "imagem": imagem,
        "quantidade_vendida": 0,
        "valor_bruto": Decimal("0"),
        "variacoes": {}
    })
    variante = registro_variante[1] if registro_variante and registro_variante[0] == pid else {}
    valores = [texto_produto(v) for v in variante.get("values") or []]
    rotulo = " / ".join(v for v in valores if v)
    if not rotulo and nome_historico.startswith(nome + " (") and nome_historico.endswith(")"):
        rotulo = nome_historico[len(nome) + 2:-1]
    if not rotulo:
        rotulo = f"Variação #{vid}" if vid else "Variação não identificada"
    chave_variante = ("id", vid) if vid else ("nome", nome_historico)
    detalhe = acumulado["variacoes"].setdefault(chave_variante, {
        "variante_id": vid,
        "nome": rotulo,
        "quantidade_vendida": 0,
        "valor_bruto": Decimal("0")
    })
    quantidade = produto["quantidade"]
    bruto = numero(item.get("price")) * quantidade
    for registro in (acumulado, detalhe):
        registro["quantidade_vendida"] += quantidade
        registro["valor_bruto"] += bruto


def resultado_ranking(ranking):
    def formato(registro):
        return {**registro, "valor_bruto": dinheiro(registro["valor_bruto"])}
    return [
        {
            **formato(produto),
            "variacoes": [
                formato(v) for v in sorted(
                    produto["variacoes"].values(),
                    key=lambda v: (-v["quantidade_vendida"], v["nome"])
                )
            ]
        }
        for produto in sorted(
            ranking.values(),
            key=lambda p: (-p["quantidade_vendida"], p["nome"])
        )
    ]


@app.get("/me/dashboard")
async def meu_dashboard(
    periodo: str = Query(default="mes_atual"),
    loja_id: str = Query(default=None),
    authorization: str = Header(default="")
):
    periodos_validos = (
        "mes_atual",
        "mes_passado",
        "semana_atual",
        "hoje",
        "7_dias",
        "30_dias",
        "todos"
    )

    if periodo not in periodos_validos:
        raise HTTPException(
            422,
            "Periodo invalido"
        )

    usuario_id = await usuario_autenticado(
        authorization
    )

    lojas = lojas_do_usuario(usuario_id)

    if not lojas:
        raise HTTPException(
            403,
            "Nenhuma loja vinculada a sua conta"
        )

    if loja_id:
        autorizadas = [
            loja for loja in lojas
            if str(loja["id"]) == loja_id
        ]

        if not autorizadas:
            raise HTTPException(
                403,
                "Voce nao tem acesso a esta loja"
            )

        loja = autorizadas[0]

    else:
        if len(lojas) != 1:
            raise HTTPException(
                400,
                "Selecione uma loja usando loja_id"
            )

        loja = lojas[0]

    if not loja.get("nuvemshop_store_id"):
        raise HTTPException(
            404,
            "Loja sem identificador Nuvemshop"
        )

    integracao = obter_integracao(
        loja["nuvemshop_store_id"]
    )

    hoje = datetime.now(FUSO_BRASIL).date()
    inicio_mes = hoje.replace(day=1)

    inicio = None
    fim = hoje

    if periodo == "mes_atual":
        inicio = inicio_mes

    elif periodo == "mes_passado":
        fim = inicio_mes - timedelta(days=1)
        inicio = fim.replace(day=1)

    elif periodo == "semana_atual":
        inicio = hoje - timedelta(days=hoje.weekday())

    elif periodo == "hoje":
        inicio = hoje

    elif periodo == "7_dias":
        inicio = hoje - timedelta(days=6)

    elif periodo == "30_dias":
        inicio = hoje - timedelta(days=29)

    # A consulta também precisa dos pedidos do mês atual para a meta.
    primeiro_dia = min(inicio, inicio_mes) if inicio is not None else None
    fim_mes_atual = inicio_mes.replace(day=monthrange(hoje.year, hoje.month)[1])
    filtros = filtros_periodo_pedidos(primeiro_dia, fim_mes_atual)

    pedidos = pedidos_validos(await consultar_pedidos_com_pagamentos(integracao, filtros))

    selecionados = []
    faturamento_mes = Decimal("0")
    pedidos_mes = 0
    datas_invalidas = 0

    for pedido in pedidos:
        data = data_local_pedido(pedido)

        if data is None:
            datas_invalidas += 1
            continue

        dia = data.date()

        if inicio_mes <= dia <= hoje:
            faturamento_mes += numero(
                receita_confirmada(pedido)
            )
            pedidos_mes += 1

        if dia > fim:
            continue

        if inicio is not None and dia < inicio:
            continue

        selecionados.append((pedido, dia))

    faturamento = Decimal("0")
    frete_total = Decimal("0")
    descontos = Decimal("0")
    quantidade_itens = 0

    vendas_diarias = {}
    ranking = {}

    catalogo = []
    catalogo_indisponivel = False
    if selecionados:
        try:
            catalogo = await consultar_produtos(integracao)
        except HTTPException:
            catalogo_indisponivel = True
    produtos_ranking, variantes_ranking = indices_ranking(catalogo)

    for pedido, dia in selecionados:

        total = numero(receita_confirmada(pedido))

        faturamento += total

        frete_total += numero(
            pedido.get("shipping_cost_customer")
        )

        descontos += numero(
            pedido.get("discount")
        )

        chave_dia = dia.isoformat()

        if chave_dia not in vendas_diarias:
            vendas_diarias[chave_dia] = {
                "data": chave_dia,
                "faturamento": Decimal("0"),
                "pedidos": 0
            }

        vendas_diarias[chave_dia][
            "faturamento"
        ] += total

        vendas_diarias[chave_dia][
            "pedidos"
        ] += 1

        for item in pedido.get("products") or []:

            produto = produto_formatado(item)

            quantidade = produto["quantidade"]
            quantidade_itens += quantidade

            acumular_ranking(ranking, item, produto, produtos_ranking, variantes_ranking)

    # Inclui dias sem vendas nos graficos.

    inicio_grafico = inicio

    if inicio_grafico is None and selecionados:
        inicio_grafico = min(
            dia for _, dia in selecionados
        )

    if inicio_grafico is not None:
        dia = inicio_grafico

        while dia <= fim:
            chave_dia = dia.isoformat()

            if chave_dia not in vendas_diarias:
                vendas_diarias[chave_dia] = {
                    "data": chave_dia,
                    "faturamento": Decimal("0"),
                    "pedidos": 0
                }

            dia += timedelta(days=1)

    grafico = [
        {
            "data": item["data"],
            "faturamento": dinheiro(
                item["faturamento"]
            ),
            "pedidos": item["pedidos"]
        }
        for item in sorted(
            vendas_diarias.values(),
            key=lambda x: x["data"]
        )
    ]

    mais_vendidos = resultado_ranking(ranking)
    estados = {}
    for pedido, _ in selecionados:
        estado, _ = destino_entrega(pedido)
        if estado in UFS_ENTREGA.values():
            estados[estado] = estados.get(estado, 0) + 1
    ranking_estados = [
        {"estado": estado, "pedidos": pedidos}
        for estado, pedidos in sorted(estados.items(), key=lambda item: (-item[1], item[0]))[:5]
    ]

    quantidade_pedidos = len(selecionados)

    return {
        "sistema": "LUCRA",
        "loja": integracao["store_id"],
        "periodo": periodo,

        "data_inicio": (
            inicio.isoformat()
            if inicio is not None else None
        ),

        "data_fim": fim.isoformat(),

        "faturamento": dinheiro(faturamento),

        "pedidos_pagos": quantidade_pedidos,

        "ticket_medio": dinheiro(
            faturamento / quantidade_pedidos
        ) if quantidade_pedidos else 0,

        "quantidade_itens": quantidade_itens,

        "itens_por_pedido": round(
            quantidade_itens / quantidade_pedidos,
            2
        ) if quantidade_pedidos else 0,

        "frete_total": dinheiro(frete_total),

        "frete_medio": dinheiro(
            frete_total / quantidade_pedidos
        ) if quantidade_pedidos else 0,

        "descontos": dinheiro(descontos),

        "faturamento_mes_atual": dinheiro(
            faturamento_mes
        ),

        "pedidos_mes_atual": pedidos_mes,

        "mes_atual": hoje.strftime("%Y-%m"),

        **await resumo_resultado(
            integracao, [pedido for pedido, _ in selecionados],
            catalogo=catalogo, catalogo_indisponivel=catalogo_indisponivel
        ),

        "vendas_diarias": grafico,

        "produtos_mais_vendidos": mais_vendidos,
        "estados_mais_compraram": ranking_estados,

        "pedidos_com_data_invalida":
            datas_invalidas
    }

