// Separador gravado pelo leitor de e-mails em `email_control.attachment_names`
// (`" | ".join(...)` no pipeline Python).
const ATTACHMENT_NAMES_SEPARATOR = '|';

/** Nomes dos anexos registrados em um e-mail; vazio quando não há nenhum. */
export function splitAttachmentNames(value: string | null | undefined): string[] {
  return (value ?? '')
    .split(ATTACHMENT_NAMES_SEPARATOR)
    .map((name) => name.trim())
    .filter(Boolean);
}
