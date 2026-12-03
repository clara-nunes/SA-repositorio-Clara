"""
Camada de persistencia (SQLite) do sistema de delivery.

Decisoes de projeto:
    - Dinheiro em INTEGER (centavos): sem imprecisao de ponto flutuante.
    - Itens do pedido guardam nome e preco NO MOMENTO da compra (snapshot):
      mudar o cardapio depois nunca altera pedidos antigos.
    - O pedido guarda tambem subtotal, desconto, taxa e total gravados,
      servindo de registro fiel do que o cliente viu.
    - Regras de integridade (CHECK, FOREIGN KEY, UNIQUE) ficam no proprio banco,
      como segunda barreira alem das validacoes do delivery.py.
    - Gravacoes em transacao: ou salva tudo, ou nada.
    - Mudanca de status com verificacao otimista (evita duas requisicoes
      simultaneas alterando o mesmo pedido).
"""

import sqlite3
from decimal import Decimal

from delivery import (
    CENTAVOS, Cliente, ErroDeNegocio, ItemCardapio, ItemPedido, Pedido,
    QUANTIDADE_MAXIMA_POR_ITEM, StatusPedido,
)


def para_centavos(valor):
    return int((Decimal(valor) * 100).to_integral_value())


def de_centavos(centavos):
    return (Decimal(centavos) / 100).quantize(CENTAVOS)


_STATUS = ", ".join(f"'{s.name}'" for s in StatusPedido)

ESQUEMA = f"""
CREATE TABLE IF NOT EXISTS clientes (
    id        INTEGER PRIMARY KEY,
    nome      TEXT NOT NULL CHECK (length(nome) >= 3),
    telefone  TEXT NOT NULL UNIQUE CHECK (length(telefone) IN (10, 11)),
    endereco  TEXT NOT NULL CHECK (length(endereco) >= 8)
);

CREATE TABLE IF NOT EXISTS itens_cardapio (
    codigo          TEXT PRIMARY KEY,
    nome            TEXT NOT NULL CHECK (length(trim(nome)) > 0),
    preco_centavos  INTEGER NOT NULL CHECK (preco_centavos > 0),
    ativo           INTEGER NOT NULL DEFAULT 1 CHECK (ativo IN (0, 1))
);

CREATE TABLE IF NOT EXISTS pedidos (
    numero                 INTEGER PRIMARY KEY AUTOINCREMENT,
    cliente_id             INTEGER NOT NULL REFERENCES clientes(id),
    endereco_entrega       TEXT NOT NULL,
    distancia_km           TEXT NOT NULL,
    status                 TEXT NOT NULL CHECK (status IN ({_STATUS})),
    cupom                  TEXT,
    subtotal_centavos      INTEGER NOT NULL CHECK (subtotal_centavos >= 0),
    desconto_centavos      INTEGER NOT NULL CHECK (desconto_centavos >= 0),
    taxa_entrega_centavos  INTEGER NOT NULL CHECK (taxa_entrega_centavos >= 0),
    total_centavos         INTEGER NOT NULL CHECK (total_centavos >= 0),
    criado_em              TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    atualizado_em          TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS itens_pedido (
    pedido_numero          INTEGER NOT NULL REFERENCES pedidos(numero) ON DELETE CASCADE,
    codigo_item            TEXT NOT NULL REFERENCES itens_cardapio(codigo),
    nome_item              TEXT NOT NULL,
    preco_unitario_centavos INTEGER NOT NULL CHECK (preco_unitario_centavos > 0),
    quantidade             INTEGER NOT NULL
        CHECK (quantidade BETWEEN 1 AND {QUANTIDADE_MAXIMA_POR_ITEM}),
    PRIMARY KEY (pedido_numero, codigo_item)
);

CREATE INDEX IF NOT EXISTS idx_pedidos_status  ON pedidos(status);
CREATE INDEX IF NOT EXISTS idx_pedidos_cliente ON pedidos(cliente_id);
"""


class Repositorio:
    """Unica porta de acesso ao banco. Use uma instancia por requisicao/thread."""

    def __init__(self, caminho="delivery.db", inicializar=True):
        self.con = sqlite3.connect(caminho)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA foreign_keys = ON")  # SQLite nao ativa por padrao.
        if inicializar:
            self.con.execute("PRAGMA journal_mode = WAL")
            self.con.executescript(ESQUEMA)

    def fechar(self):
        self.con.close()

    # ---------- Cardapio ----------

    def popular_cardapio(self, itens):
        """Insere itens que ainda nao existem (seguro para rodar varias vezes)."""
        with self.con:
            self.con.executemany(
                "INSERT OR IGNORE INTO itens_cardapio(codigo, nome, preco_centavos) "
                "VALUES (?, ?, ?)",
                [(i.codigo, i.nome, para_centavos(i.preco)) for i in itens],
            )

    def listar_cardapio(self):
        linhas = self.con.execute(
            "SELECT codigo, nome, preco_centavos FROM itens_cardapio "
            "WHERE ativo = 1 ORDER BY codigo"
        )
        return [ItemCardapio(r["codigo"], r["nome"], de_centavos(r["preco_centavos"]))
                for r in linhas]

    def buscar_item(self, codigo):
        codigo = str(codigo).strip().upper()
        r = self.con.execute(
            "SELECT codigo, nome, preco_centavos FROM itens_cardapio "
            "WHERE codigo = ? AND ativo = 1", (codigo,)
        ).fetchone()
        if r is None:
            raise ErroDeNegocio(f"O item '{codigo}' nao existe no cardapio.")
        return ItemCardapio(r["codigo"], r["nome"], de_centavos(r["preco_centavos"]))

    # ---------- Pedidos ----------

    def criar_pedido(self, p):
        """Grava cliente, pedido e itens em uma unica transacao. Define p.numero."""
        c = p.cliente
        with self.con:  # commit automatico; rollback se qualquer passo falhar.
            self.con.execute(
                "INSERT INTO clientes(nome, telefone, endereco) VALUES (?, ?, ?) "
                "ON CONFLICT(telefone) DO UPDATE SET "
                "nome = excluded.nome, endereco = excluded.endereco",
                (c.nome, c.telefone, c.endereco),
            )
            cliente_id = self.con.execute(
                "SELECT id FROM clientes WHERE telefone = ?", (c.telefone,)
            ).fetchone()["id"]
            cur = self.con.execute(
                "INSERT INTO pedidos(cliente_id, endereco_entrega, distancia_km, status, "
                "cupom, subtotal_centavos, desconto_centavos, taxa_entrega_centavos, "
                "total_centavos) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cliente_id, c.endereco, str(p.distancia_km), p.status.name, p._cupom,
                 para_centavos(p.subtotal), para_centavos(p.desconto),
                 para_centavos(p.taxa_entrega), para_centavos(p.total)),
            )
            numero = cur.lastrowid
            self.con.executemany(
                "INSERT INTO itens_pedido(pedido_numero, codigo_item, nome_item, "
                "preco_unitario_centavos, quantidade) VALUES (?, ?, ?, ?, ?)",
                [(numero, i.item.codigo, i.item.nome, para_centavos(i.item.preco),
                  i.quantidade) for i in p.itens],
            )
        p.numero = numero
        return numero

    def atualizar_status(self, numero, de, para):
        """Muda o status somente se ele ainda for 'de' (controle de concorrencia)."""
        with self.con:
            cur = self.con.execute(
                "UPDATE pedidos SET status = ?, atualizado_em = CURRENT_TIMESTAMP "
                "WHERE numero = ? AND status = ?", (para.name, numero, de.name)
            )
        if cur.rowcount == 0:
            raise ErroDeNegocio("O pedido foi alterado por outra operacao. Recarregue.")

    def buscar_pedido(self, numero):
        """Reconstroi um Pedido (com os precos da epoca da compra)."""
        r = self.con.execute(
            "SELECT p.*, c.nome, c.telefone FROM pedidos p "
            "JOIN clientes c ON c.id = p.cliente_id WHERE p.numero = ?", (numero,)
        ).fetchone()
        if r is None:
            raise LookupError("Pedido nao encontrado.")
        cliente = Cliente(r["nome"], r["telefone"], r["endereco_entrega"])
        pedido = Pedido(r["numero"], cliente, r["distancia_km"])
        pedido.status = StatusPedido[r["status"]]
        pedido._cupom = r["cupom"]  # Restaura estado interno gravado no banco.
        pedido._itens = [
            ItemPedido(ItemCardapio(i["codigo_item"], i["nome_item"],
                                    de_centavos(i["preco_unitario_centavos"])),
                       i["quantidade"])
            for i in self.con.execute(
                "SELECT * FROM itens_pedido WHERE pedido_numero = ? ORDER BY rowid",
                (numero,))
        ]
        return pedido

    def listar_pedidos(self, limite=50):
        linhas = self.con.execute(
            "SELECT p.numero, p.status, p.total_centavos, p.criado_em, c.nome "
            "FROM pedidos p JOIN clientes c ON c.id = p.cliente_id "
            "ORDER BY p.numero DESC LIMIT ?", (limite,)
        )
        return [{
            "numero": r["numero"], "cliente": r["nome"], "criado_em": r["criado_em"],
            "status_codigo": r["status"], "status": StatusPedido[r["status"]].value,
            "total": str(de_centavos(r["total_centavos"])),
        } for r in linhas]