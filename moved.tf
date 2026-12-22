# SEC-95: runnerd mode gives these count. A pool with the mode off keeps each object at index 0, so its upgrade from
# 7.0.1 replaces and destroys nothing (tests/test_upgrade_mode_off.py).

moved {
  from = module.registration
  to   = module.registration[0]
}

moved {
  from = module.deregistration
  to   = module.deregistration[0]
}

moved {
  from = module.userdata
  to   = module.userdata[0]
}

moved {
  from = module.instance-profile
  to   = module.instance-profile[0]
}

moved {
  from = aws_iam_policy.required
  to   = aws_iam_policy.required[0]
}

moved {
  from = tls_private_key.actions-runner
  to   = tls_private_key.actions-runner[0]
}

moved {
  from = aws_key_pair.actions-runner
  to   = aws_key_pair.actions-runner[0]
}

moved {
  from = aws_vpc_security_group_ingress_rule.ssh
  to   = aws_vpc_security_group_ingress_rule.ssh[0]
}

moved {
  from = aws_vpc_security_group_ingress_rule.icmp
  to   = aws_vpc_security_group_ingress_rule.icmp[0]
}

moved {
  from = aws_cloudwatch_metric_alarm.idle_runners_low
  to   = aws_cloudwatch_metric_alarm.idle_runners_low[0]
}

moved {
  from = aws_cloudwatch_metric_alarm.idle_runners_high
  to   = aws_cloudwatch_metric_alarm.idle_runners_high[0]
}

moved {
  from = aws_autoscaling_policy.scale_out
  to   = aws_autoscaling_policy.scale_out[0]
}

moved {
  from = aws_autoscaling_policy.scale_in
  to   = aws_autoscaling_policy.scale_in[0]
}

moved {
  from = aws_cloudwatch_metric_alarm.runner_registration_gap
  to   = aws_cloudwatch_metric_alarm.runner_registration_gap[0]
}

moved {
  from = aws_autoscaling_lifecycle_hook.terminating
  to   = aws_autoscaling_lifecycle_hook.terminating[0]
}
