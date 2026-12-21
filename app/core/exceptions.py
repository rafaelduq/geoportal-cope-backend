"""Exceções de domínio e segurança do Geoportal do COPE (mensagens em pt-BR)."""


class ErroSegurancaGeoportal(Exception):
    """Exceção base para erros de negócio e segurança tratados pela API."""

    codigo_erro: str = "ERRO_GEOPORTAL"
    status_http: int = 500
    mensagem_padrao: str = "Erro interno ao processar a solicitação."

    def __init__(self, mensagem: str | None = None, *, codigo_erro: str | None = None) -> None:
        self.mensagem = mensagem or self.mensagem_padrao
        if codigo_erro:
            self.codigo_erro = codigo_erro
        super().__init__(self.mensagem)


class NaoAutenticadoError(ErroSegurancaGeoportal):
    """Credencial ausente, expirada ou inválida."""

    codigo_erro = "NAO_AUTENTICADO"
    status_http = 401
    mensagem_padrao = "Autenticação obrigatória para acessar este recurso."


class ContaInativaOuBloqueadaError(ErroSegurancaGeoportal):
    """Conta de usuário com status_conta diferente de ATIVA."""

    codigo_erro = "CONTA_NAO_ATIVA"
    status_http = 403
    mensagem_padrao = "Acesso negado: conta inativa ou bloqueada no servidor."


class AcessoNegadoError(ErroSegurancaGeoportal):
    """Negação genérica fail-closed por política RBAC/ABAC."""

    codigo_erro = "ACESSO_NEGADO"
    status_http = 403
    mensagem_padrao = "Você não possui permissão para realizar esta operação."


class SegregacaoAdminError(ErroSegurancaGeoportal):
    """Bloqueio server-side de segregação de funções para o perfil ADMIN."""

    codigo_erro = "VIOLACAO_SEGREGACAO_ADMIN"
    status_http = 403
    mensagem_padrao = (
        "Operação bloqueada por segregação de funções: o perfil ADMIN não pode "
        "baixar, recortar ou visualizar tiles de cenas RESTRITA."
    )


class CenaRestritaRequerLiberacaoError(ErroSegurancaGeoportal):
    """Cena descoberta na grade de 0,5° mas ainda sem liberação formal."""

    codigo_erro = "LIBERACAO_ACESSO_OBRIGATORIA"
    status_http = 403
    mensagem_padrao = (
        "Esta cena possui classificação RESTRITA. Solicite liberação formal de acesso "
        "antes de visualizar ou baixar o conteúdo."
    )


class RecursoNaoEncontradoError(ErroSegurancaGeoportal):
    """Recurso inexistente ou omitido em escopo SILENCIOSO."""

    codigo_erro = "RECURSO_NAO_ENCONTRADO"
    status_http = 404
    mensagem_padrao = "Recurso não encontrado."


class RequisicaoInvalidaError(ErroSegurancaGeoportal):
    """Parâmetros de entrada inválidos."""

    codigo_erro = "REQUISICAO_INVALIDA"
    status_http = 400
    mensagem_padrao = "Parâmetros de requisição inválidos."
