# Lab 03: static stability, measured.
#
# Two paths to the same outcome behind one ALB:
#   Path A relies on the EC2 control plane to replace capacity after an
#   AZ loss. Path B is pre-provisioned at full post-failure capacity in
#   each AZ, so zone loss requires no API call at all.
#
# THIS STACK COSTS MONEY. It creates six EC2 instances and an
# internet-facing ALB. Tear it down with `terraform destroy` when done.

terraform {
  required_version = ">= 1.9.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.0"
    }
  }
}

provider "aws" {
  region = var.region
}

locals {
  name = "static-stability"
}

# Latest Amazon Linux 2023 x86_64. Both paths boot the same image so
# the measured difference is architecture, not AMI.
data "aws_ami" "al2023" {
  most_recent = true
  owners      = ["amazon"]

  filter {
    name   = "name"
    values = ["al2023-ami-2023.*-x86_64"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }
}

# Blast radius: a new VPC. Touches nothing outside itself.
resource "aws_vpc" "lab" {
  cidr_block           = "10.42.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = {
    Name = local.name
  }
}

# Blast radius: attaches to the lab VPC only.
resource "aws_internet_gateway" "lab" {
  vpc_id = aws_vpc.lab.id

  tags = {
    Name = local.name
  }
}

# One public subnet per AZ. The subnet's availability_zone_id output is
# the physical zone; the name in var.azs is this account's alias.
# Blast radius: new subnets inside the lab VPC only.
resource "aws_subnet" "lab" {
  count = 2

  vpc_id                  = aws_vpc.lab.id
  cidr_block              = cidrsubnet(aws_vpc.lab.cidr_block, 8, count.index)
  availability_zone       = var.azs[count.index]
  map_public_ip_on_launch = true

  tags = {
    Name = "${local.name}-${var.azs[count.index]}"
  }
}

# Blast radius: routing for the lab VPC only.
resource "aws_route_table" "lab" {
  vpc_id = aws_vpc.lab.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.lab.id
  }

  tags = {
    Name = local.name
  }
}

# Blast radius: binds the lab subnets to the lab route table only.
resource "aws_route_table_association" "lab" {
  count = 2

  subnet_id      = aws_subnet.lab[count.index].id
  route_table_id = aws_route_table.lab.id
}

# Blast radius: new security group; admits port 80 from the internet
# to the ALB only.
resource "aws_security_group" "alb" {
  name        = "${local.name}-alb"
  description = "HTTP from anywhere to the lab ALB"
  vpc_id      = aws_vpc.lab.id

  ingress {
    description = "HTTP"
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name = "${local.name}-alb"
  }
}

# Blast radius: new security group; instances accept port 80 from the
# ALB only. Egress open so instance bootstrap can install a web server.
resource "aws_security_group" "instances" {
  name        = "${local.name}-instances"
  description = "HTTP from the lab ALB to the lab instances"
  vpc_id      = aws_vpc.lab.id

  ingress {
    description     = "HTTP from ALB"
    from_port       = 80
    to_port         = 80
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name = "${local.name}-instances"
  }
}

# Shared launch template: both paths boot the identical workload, a web
# server whose index page reports the instance's AZ name and AZ ID.
# Blast radius: none by itself; instances come from the ASGs below.
resource "aws_launch_template" "web" {
  name_prefix            = "${local.name}-"
  image_id               = data.aws_ami.al2023.id
  instance_type          = var.instance_type
  key_name               = var.key_name
  vpc_security_group_ids = [aws_security_group.instances.id]

  metadata_options {
    http_tokens   = "required"
    http_endpoint = "enabled"
  }

  user_data = base64encode(<<-EOT
    #!/bin/bash
    dnf -y install nginx
    TOKEN=$(curl -sX PUT http://169.254.169.254/latest/api/token \
      -H "X-aws-ec2-metadata-token-ttl-seconds: 300")
    AZ=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" \
      http://169.254.169.254/latest/meta-data/placement/availability-zone)
    AZ_ID=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" \
      http://169.254.169.254/latest/meta-data/placement/availability-zone-id)
    ID=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" \
      http://169.254.169.254/latest/meta-data/instance-id)
    echo "$ID serving from $AZ ($AZ_ID)" > /usr/share/nginx/html/index.html
    systemctl enable --now nginx
  EOT
  )
}

# Blast radius: an internet-facing ALB in the lab VPC. Billed hourly
# from the moment it exists.
resource "aws_lb" "lab" {
  name               = local.name
  internal           = false
  load_balancer_type = "application"
  security_groups    = [aws_security_group.alb.id]
  subnets            = aws_subnet.lab[*].id

  tags = {
    Name = local.name
  }
}

# Target groups for the two paths. deregistration_delay is short so the
# measurement reflects capacity, not draining timers.
# Blast radius: a new target group in the lab VPC only.
resource "aws_lb_target_group" "path_a" {
  name                 = "${local.name}-tg-a"
  port                 = 80
  protocol             = "HTTP"
  vpc_id               = aws_vpc.lab.id
  deregistration_delay = 30

  health_check {
    path                = "/"
    interval            = 10
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 2
  }
}

# Blast radius: a new target group in the lab VPC only.
resource "aws_lb_target_group" "path_b" {
  name                 = "${local.name}-tg-b"
  port                 = 80
  protocol             = "HTTP"
  vpc_id               = aws_vpc.lab.id
  deregistration_delay = 30

  health_check {
    path                = "/"
    interval            = 10
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 2
  }
}

# Blast radius: attaches to the lab ALB only.
resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.lab.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type = "fixed-response"

    fixed_response {
      content_type = "text/plain"
      message_body = "static-stability lab: use /path-a/ or /path-b/"
      status_code  = "200"
    }
  }
}

# Blast radius: a rule on the lab listener only.
resource "aws_lb_listener_rule" "path_a" {
  listener_arn = aws_lb_listener.http.arn
  priority     = 10

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.path_a.arn
  }

  condition {
    path_pattern {
      values = ["/path-a*"]
    }
  }
}

# Blast radius: a rule on the lab listener only.
resource "aws_lb_listener_rule" "path_b" {
  listener_arn = aws_lb_listener.http.arn
  priority     = 20

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.path_b.arn
  }

  condition {
    path_pattern {
      values = ["/path-b*"]
    }
  }
}

# PATH A: control-plane-dependent failover.
# Steady state is one instance per AZ, which is full capacity only
# while both zones are up. When a zone is lost, restoring capacity
# means the ASG calling the EC2 control plane (RunInstances) in the
# surviving zone. If that control plane is degraded, this path stays
# under capacity; lab 04 injects exactly that failure.
# Blast radius: creates and terminates its own instances only.
resource "aws_autoscaling_group" "path_a" {
  name                      = "${local.name}-path-a"
  min_size                  = 2
  max_size                  = 4
  desired_capacity          = 2
  vpc_zone_identifier       = aws_subnet.lab[*].id
  target_group_arns         = [aws_lb_target_group.path_a.arn]
  health_check_type         = "ELB"
  health_check_grace_period = 90

  launch_template {
    id      = aws_launch_template.web.id
    version = "$Latest"
  }

  tag {
    key                 = "Name"
    value               = "${local.name}-path-a"
    propagate_at_launch = true
  }

  # Tag key and value match the defaults of the FIS scenario used in
  # lab 04, so its Stop-ASG-Instances and Pause-ASG-Scaling actions
  # target this group without edits.
  tag {
    key                 = "AzImpairmentPower"
    value               = "IceAsg"
    propagate_at_launch = true
  }
}

# The scale-out mechanism for path A. Every route this policy has to
# more capacity terminates in ec2:RunInstances against the control
# plane; when that call fails, the policy is a no-op.
# Blast radius: adjusts path A's desired capacity between 2 and 4.
resource "aws_autoscaling_policy" "path_a_cpu" {
  name                   = "${local.name}-path-a-cpu"
  autoscaling_group_name = aws_autoscaling_group.path_a.name
  policy_type            = "TargetTrackingScaling"

  target_tracking_configuration {
    predefined_metric_specification {
      predefined_metric_type = "ASGAverageCPUUtilization"
    }
    target_value = 50
  }
}

# PATH B: statically stable.
# Pre-provisioned at full post-failure capacity: two instances per AZ,
# either AZ alone carries the whole load. Zone loss removes capacity
# the service does not need in order to stay up, so recovery requires
# zero API calls. The cost is running double at steady state; that is
# the trade being measured, not hidden.
# Blast radius: creates and terminates its own instances only.
resource "aws_autoscaling_group" "path_b" {
  name                      = "${local.name}-path-b"
  min_size                  = 4
  max_size                  = 4
  desired_capacity          = 4
  vpc_zone_identifier       = aws_subnet.lab[*].id
  target_group_arns         = [aws_lb_target_group.path_b.arn]
  health_check_type         = "ELB"
  health_check_grace_period = 90

  launch_template {
    id      = aws_launch_template.web.id
    version = "$Latest"
  }

  tag {
    key                 = "Name"
    value               = "${local.name}-path-b"
    propagate_at_launch = true
  }

  # Same lab 04 targeting tag as path A: the game day must hit both
  # paths with the same fault for the comparison to be honest.
  tag {
    key                 = "AzImpairmentPower"
    value               = "IceAsg"
    propagate_at_launch = true
  }
}
