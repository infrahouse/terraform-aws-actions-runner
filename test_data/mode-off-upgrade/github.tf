# A name prefix, not a fixed name: the secret doesn't collide with another stack's while one is being destroyed.
resource "aws_secretsmanager_secret" "github_token" {
  description             = "GitHub token of the mode-off upgrade test's pool"
  name_prefix             = "mode-off-upgrade-github-token-"
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "github_token" {
  secret_id     = aws_secretsmanager_secret.github_token.id
  secret_string = var.github_token
}
