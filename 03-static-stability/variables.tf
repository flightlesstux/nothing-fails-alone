variable "region" {
  description = "AWS region to deploy into. No default on purpose: creating EC2 capacity in a region you did not consciously pick is how lab costs surprise people."
  type        = string
}

variable "azs" {
  description = "Exactly two Availability Zone names, e.g. [\"eu-west-1a\", \"eu-west-1b\"]. Names are account-scoped aliases; the physical zone IDs actually in use are in the availability_zones output."
  type        = list(string)

  validation {
    condition     = length(var.azs) == 2
    error_message = "azs must contain exactly two Availability Zone names. The comparison is one failed zone against one surviving zone; more zones blur the measurement."
  }
}

variable "instance_type" {
  description = "Instance type for both paths. Both paths must use the same type or the comparison measures instance startup differences, not architecture."
  type        = string
  default     = "t3.micro"
}

variable "key_name" {
  description = "Optional EC2 key pair name for SSH access to the instances. Leave null for none; nothing in the lab needs SSH."
  type        = string
  default     = null
}
