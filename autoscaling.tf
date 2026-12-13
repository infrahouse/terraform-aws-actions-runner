# Scaling on idle runners, for a pool with the mode off. A runnerd pool is a fixed number of hosts.
resource "aws_cloudwatch_metric_alarm" "idle_runners_low" {
  count               = var.enable_runnerd ? 0 : 1
  alarm_name          = "IdleRunnersTooLow-${aws_autoscaling_group.actions-runner.name}"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = max(1, ceil(var.autoscaling_scaleout_evaluation_period / 60))
  metric_name         = "IdleRunners"
  namespace           = "GitHubRunners"
  period              = 60
  statistic           = "Average"
  threshold           = var.idle_runners_target_count
  alarm_description   = "Idle runners below safe threshold"
  dimensions = {
    asg_name = aws_autoscaling_group.actions-runner.name
  }

  alarm_actions = [aws_autoscaling_policy.scale_out[0].arn]
}

resource "aws_cloudwatch_metric_alarm" "idle_runners_high" {
  count               = var.enable_runnerd ? 0 : 1
  alarm_name          = "IdleRunnersTooHigh-${aws_autoscaling_group.actions-runner.name}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3
  metric_name         = "IdleRunners"
  namespace           = "GitHubRunners"
  period              = 60
  statistic           = "Average"
  threshold           = var.idle_runners_target_count
  alarm_description   = "Too many idle runners"
  dimensions = {
    asg_name = aws_autoscaling_group.actions-runner.name
  }

  alarm_actions = [aws_autoscaling_policy.scale_in[0].arn]
}

resource "aws_autoscaling_policy" "scale_out" {
  count                  = var.enable_runnerd ? 0 : 1
  name                   = "scale-out-idle-runners"
  scaling_adjustment     = var.autoscaling_step
  adjustment_type        = "ChangeInCapacity"
  cooldown               = var.autoscaling_scaleout_evaluation_period
  autoscaling_group_name = aws_autoscaling_group.actions-runner.name
  policy_type            = "SimpleScaling"
}

resource "aws_autoscaling_policy" "scale_in" {
  count                  = var.enable_runnerd ? 0 : 1
  name                   = "scale-in-idle-runners"
  scaling_adjustment     = -var.autoscaling_step
  adjustment_type        = "ChangeInCapacity"
  cooldown               = 180
  autoscaling_group_name = aws_autoscaling_group.actions-runner.name
  policy_type            = "SimpleScaling"
}
