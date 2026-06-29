output "alb_dns_name" {
  description = "Public DNS name of the ALB. /path-a/ and /path-b/ route to the two paths."
  value       = aws_lb.lab.dns_name
}

output "asg_path_a_name" {
  description = "Auto Scaling group for path A (control-plane-dependent failover)."
  value       = aws_autoscaling_group.path_a.name
}

output "asg_path_b_name" {
  description = "Auto Scaling group for path B (statically stable, pre-provisioned)."
  value       = aws_autoscaling_group.path_b.name
}

output "target_group_a_arn" {
  description = "Target group ARN for path A; measure.py polls its target health."
  value       = aws_lb_target_group.path_a.arn
}

output "target_group_b_arn" {
  description = "Target group ARN for path B; measure.py polls its target health."
  value       = aws_lb_target_group.path_b.arn
}

output "availability_zones" {
  description = "AZ name to AZ ID for the zones in use. The name is this account's alias; the ID is the physical zone and is what incident reports and lab 04's experiment templates need."
  value = {
    for s in aws_subnet.lab : s.availability_zone => s.availability_zone_id
  }
}
