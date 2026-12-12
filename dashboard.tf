locals {
  dashboard_region = data.aws_region.current.name

  dashboard_alarm_arns = concat(
    [
      aws_cloudwatch_metric_alarm.cpu_utilization_alarm.arn,
      aws_cloudwatch_metric_alarm.asg_zero_in_service.arn,
      aws_cloudwatch_metric_alarm.asg_launch_stuck.arn,
    ],
    aws_cloudwatch_metric_alarm.runner_registration_gap[*].arn,
    aws_cloudwatch_metric_alarm.idle_runners_low[*].arn,
    aws_cloudwatch_metric_alarm.idle_runners_high[*].arn,
    aws_cloudwatch_metric_alarm.asg_at_max[*].arn,
    aws_cloudwatch_metric_alarm.asg_saturated_at_max[*].arn,
    aws_cloudwatch_metric_alarm.warm_pool_empty[*].arn,
    aws_cloudwatch_metric_alarm.runnerd_no_listening_runner[*].arn,
    aws_cloudwatch_metric_alarm.runnerd_hosts_below_size[*].arn,
  )

  # The pool's Lambdas: all three with the mode off, record_metric alone in runnerd mode.
  dashboard_lambdas = concat(
    [for name in module.registration[*].lambda_name : { label = "registration", name = name }],
    [for name in module.deregistration[*].lambda_name : { label = "deregistration", name = name }],
    [{ label = "record_metric", name = module.record_metric.lambda_name }],
  )
  # A widget's metric rows: the first names the metric, the others repeat it with ".".
  dashboard_lambda_rows = {
    for metric, stat in { Invocations = "Sum", Errors = "Sum", Throttles = "Sum", Duration = "p95" } : metric => [
      for index, lambda in local.dashboard_lambdas : concat(
        index == 0 ? ["AWS/Lambda", metric, "FunctionName"] : [".", ".", "."],
        [
          lambda.name,
          { label = stat == "p95" ? "${lambda.label} p95" : lambda.label, stat = stat },
        ],
      )
    ]
  }

  dashboard_identity_line = join(" · ", compact([
    "**env:** ${var.environment}",
    length(var.extra_labels) > 0 ? "**labels:** ${join(", ", var.extra_labels)}" : "",
    "**region:** ${local.dashboard_region}",
  ]))

  dashboard_widgets = concat(
    # -----------------------------------------------------------------------
    # Identity + Alarms
    # -----------------------------------------------------------------------
    [
      {
        type   = "text"
        x      = 0
        y      = 0
        width  = 24
        height = 2
        properties = {
          markdown = "# ${local.asg_name}\n${local.dashboard_identity_line}"
        }
      },
      {
        type   = "text"
        x      = 0
        y      = 2
        width  = 24
        height = 1
        properties = {
          markdown = "## Alarms"
        }
      },
      {
        type   = "alarm"
        x      = 0
        y      = 3
        width  = 24
        height = 4
        properties = {
          title  = "Alarm state"
          alarms = local.dashboard_alarm_arns
        }
      },

      # -----------------------------------------------------------------------
      # GitHub
      # -----------------------------------------------------------------------
      {
        type   = "text"
        x      = 0
        y      = 7
        width  = 24
        height = 1
        properties = {
          markdown = "## GitHub"
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 8
        width  = 12
        height = 6
        # A runnerd pool doesn't scale on idle runners: no scale target to draw.
        properties = merge(
          {
            title  = var.enable_runnerd ? "Runners (Idle / Busy)" : "Runners (Idle / Busy) with scale thresholds"
            view   = "timeSeries"
            region = local.dashboard_region
            period = 60
            metrics = [
              ["GitHubRunners", "IdleRunners", "asg_name", local.asg_name, { label = "Idle", stat = "Average" }],
              [".", "BusyRunners", ".", ".", { label = "Busy", stat = "Average" }],
            ]
            yAxis = {
              left = { min = 0 }
            }
          },
          {
            for name, annotations in {
              annotations = {
                horizontal = [
                  {
                    value = var.idle_runners_target_count, label = "Idle scale target (low / high)", color = "#d62728"
                  },
                ]
              }
            } : name => annotations if !var.enable_runnerd
          },
        )
      },
      {
        type   = "metric"
        x      = 12
        y      = 8
        width  = 12
        height = 6
        properties = {
          title  = "Utilization %"
          view   = "timeSeries"
          region = local.dashboard_region
          period = 60
          metrics = [
            [
              {
                expression = "IF((busy + idle) > 0, 100 * busy / (busy + idle), 0)"
                label      = "Utilization %"
                id         = "util"
              }
            ],
            ["GitHubRunners", "BusyRunners", "asg_name", local.asg_name, { id = "busy", visible = false, stat = "Average" }],
            [".", "IdleRunners", ".", ".", { id = "idle", visible = false, stat = "Average" }],
          ]
          yAxis = {
            left = { min = 0, max = 100 }
          }
        }
      },

      # -----------------------------------------------------------------------
      # ASG
      # -----------------------------------------------------------------------
      {
        type   = "text"
        x      = 0
        y      = 14
        width  = 24
        height = 1
        properties = {
          markdown = "## ASG"
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 15
        width  = 24
        height = 6
        properties = {
          title  = "Fleet size (capacity, left) and transients (count, right)"
          view   = "timeSeries"
          region = local.dashboard_region
          period = 60
          metrics = [
            ["AWS/AutoScaling", "GroupDesiredCapacity", "AutoScalingGroupName", local.asg_name, { label = "Desired", stat = "Average" }],
            [".", "GroupInServiceInstances", ".", ".", { label = "In service", stat = "Average" }],
            [".", "GroupMinSize", ".", ".", { label = "Min", stat = "Average" }],
            [".", "GroupMaxSize", ".", ".", { label = "Max", stat = "Average" }],
            [".", "GroupPendingInstances", ".", ".", { label = "Pending (r)", stat = "Average", yAxis = "right" }],
            [".", "GroupTerminatingInstances", ".", ".", { label = "Terminating (r)", stat = "Average", yAxis = "right" }],
            [".", "GroupStandbyInstances", ".", ".", { label = "Standby (r)", stat = "Average", yAxis = "right" }],
          ]
          yAxis = {
            left  = { min = 0, label = "Capacity" }
            right = { min = 0, label = "Transient count" }
          }
        }
      },
    ],
    local.warm_pool_enabled ? [
      {
        type   = "metric"
        x      = 0
        y      = 21
        width  = 12
        height = 6
        properties = {
          title  = "Warm pool"
          view   = "timeSeries"
          region = local.dashboard_region
          period = 60
          metrics = [
            ["AWS/AutoScaling", "WarmPoolDesiredCapacity", "AutoScalingGroupName", local.asg_name, { label = "Desired", stat = "Average" }],
            [".", "WarmPoolWarmedCapacity", ".", ".", { label = "Warmed", stat = "Average" }],
            [".", "WarmPoolPendingCapacity", ".", ".", { label = "Pending", stat = "Average" }],
            [".", "WarmPoolTerminatingCapacity", ".", ".", { label = "Terminating", stat = "Average" }],
          ]
          yAxis = {
            left = { min = 0 }
          }
        }
      },
    ] : [],
    [
      {
        type   = "metric"
        x      = local.warm_pool_enabled ? 12 : 0
        y      = 21
        width  = local.warm_pool_enabled ? 12 : 24
        height = 6
        properties = {
          title  = "EC2 status check failures"
          view   = "timeSeries"
          region = local.dashboard_region
          period = 60
          metrics = [
            ["AWS/EC2", "StatusCheckFailed", "AutoScalingGroupName", local.asg_name, { label = "StatusCheckFailed (sum)", stat = "Sum" }],
          ]
          yAxis = {
            left = { min = 0 }
          }
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 27
        width  = 24
        height = 6
        properties = {
          title  = "EC2 CPU (fleet)"
          view   = "timeSeries"
          region = local.dashboard_region
          period = 60
          metrics = [
            ["AWS/EC2", "CPUUtilization", "AutoScalingGroupName", local.asg_name, { label = "Average", stat = "Average" }],
            ["AWS/EC2", "CPUUtilization", "AutoScalingGroupName", local.asg_name, { label = "p95", stat = "p95" }],
          ]
          yAxis = {
            left = { min = 0, max = 100, label = "CPU %" }
          }
        }
      },

      # -----------------------------------------------------------------------
      # Lambda
      # -----------------------------------------------------------------------
      {
        type   = "text"
        x      = 0
        y      = 33
        width  = 24
        height = 1
        properties = {
          markdown = "## Lambda"
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 34
        width  = 8
        height = 6
        properties = {
          title   = "Invocations"
          view    = "timeSeries"
          region  = local.dashboard_region
          period  = 60
          metrics = local.dashboard_lambda_rows["Invocations"]
          yAxis = {
            left = { min = 0 }
          }
        }
      },
      {
        type   = "metric"
        x      = 8
        y      = 34
        width  = 8
        height = 6
        properties = {
          title   = "Errors"
          view    = "timeSeries"
          region  = local.dashboard_region
          period  = 60
          metrics = local.dashboard_lambda_rows["Errors"]
          yAxis = {
            left = { min = 0 }
          }
        }
      },
      {
        type   = "metric"
        x      = 16
        y      = 34
        width  = 8
        height = 6
        properties = {
          title   = "Throttles"
          view    = "timeSeries"
          region  = local.dashboard_region
          period  = 60
          metrics = local.dashboard_lambda_rows["Throttles"]
          yAxis = {
            left = { min = 0 }
          }
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 40
        width  = 24
        height = 6
        properties = {
          title   = "p95 duration"
          view    = "timeSeries"
          region  = local.dashboard_region
          period  = 60
          metrics = local.dashboard_lambda_rows["Duration"]
          yAxis = {
            left = { min = 0, label = "ms" }
          }
        }
      },
    ],
  )
}

resource "aws_cloudwatch_dashboard" "actions_runner" {
  dashboard_name = aws_autoscaling_group.actions-runner.name

  dashboard_body = jsonencode({
    widgets = local.dashboard_widgets
  })
}
