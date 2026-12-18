# IAM policy guide (least privilege, nothing is created automatically)

Create a dedicated group/user (e.g. `a1hunter`) and the policy below **yourself** in the Console. The tool never creates or edits IAM.
Replace `<TARGET>` with the compartment where the VM will live and `<NET>` with the compartment of the subnet (may be the same).

| Tool step (API) | Permission(s) | Statement | Why | Scope | Verified in Oracle docs? |
|---|---|---|---|---|---|
| `CreateComputeCapacityReport` | `COMPUTE_CAPACITY_REPORT_CREATE` | `Allow group a1hunter to manage compute-capacity-reports in tenancy` | the watcher's only recurring call. **It is a create/`manage` permission although the report is informational** | tenancy (the report compartment must be the root) | yes (permission name); verb `manage` per the verb table/your prompt — confirm if you get 404 |
| `GetTenancy`, `ListRegionSubscriptions`, `ListAvailabilityDomains` | tenancy/AD inspect | `Allow group a1hunter to inspect tenancies in tenancy` | home region + ADs | tenancy | **no** — exact resource-type not confirmed; `doctor` will show a 403/404 and the failing call |
| `ListCompartments` | `COMPARTMENT_INSPECT` | `Allow group a1hunter to inspect compartments in tenancy` | find all compartments to inventory A1/volumes | tenancy | partially |
| `ListInstances`, `GetInstance`, `ListVnicAttachments` | `INSTANCE_READ`, … | `Allow group a1hunter to read instance-family in tenancy` | inventory of **every** compartment (A1 usage) + tracking | tenancy | yes (`ListInstances` = `INSTANCE_READ`) |
| `ListVolumes`, `ListBootVolumes` | volume inspect/read | `Allow group a1hunter to read volume-family in tenancy` | storage allowance incl. orphaned volumes | tenancy | resource-type grouping assumed; narrow later if you wish |
| `ListImages`, `GetImage` | `INSTANCE_IMAGE_READ` | `Allow group a1hunter to read instance-images in tenancy` | pick/verify the aarch64 platform image | tenancy | yes (listed for LaunchInstance) |
| `GetSubnet`, `GetRouteTable`, `GetInternetGateway`, `GetSecurityList`, NSG reads, `GetVnic` | network read | `Allow group a1hunter to read virtual-network-family in compartment <NET>` | network suitability check | `<NET>` | yes (family read) |
| `GetResourceAvailability` (Limits) — *optional cross-check* | limits read | `Allow group a1hunter to inspect resource-availability in tenancy` | A1 core/memory availability | tenancy | **no** — if denied the tool prints a WARN and continues with the manual numbers |
| **`LaunchInstance`** — only needed for `--arm-launch` | `INSTANCE_CREATE`, `INSTANCE_IMAGE_READ`, `VNIC_CREATE`, `VNIC_ATTACH`, `SUBNET_ATTACH` (+ NSG: `NETWORK_SECURITY_GROUP_UPDATE_MEMBERS`, `VNIC_ASSOCIATE_NETWORK_SECURITY_GROUP`) | `Allow group a1hunter to manage instances in compartment <TARGET>` + `Allow group a1hunter to use vnics in compartment <NET>` + `Allow group a1hunter to use subnets in compartment <NET>` (+ `use network-security-groups in compartment <NET>` if you use NSGs) | Oracle's verb table says LaunchInstance needs *manage instances, read instance-images, use vnics, use subnets* | `<TARGET>`, `<NET>` | yes |

Sources: the *Permissions Required for Each API Operation* and *Details for Verb + Resource-Type Combinations* pages of the Core Services policy reference
(`https://docs.oracle.com/en-us/iaas/Content/Identity/policyreference/…`), checked 2026-12-18.

## Watch-only users
Omit the whole `LaunchInstance` row. Without it the tool **cannot** create anything, even if armed — a useful second lock.

## Honest limitation
`INSTANCE_CREATE` lives under `manage instances`, which also contains `INSTANCE_DELETE`. IAM verbs cannot express "create but never delete".
The code contains no terminate/delete call (tested), but if you want IAM to enforce it too, try a permission-restricted statement:

```
Allow group a1hunter to manage instances in compartment <TARGET>
  where any {request.permission='INSTANCE_CREATE', request.permission='INSTANCE_READ',
             request.permission='INSTANCE_INSPECT'}
```
This `request.permission` condition form is documented by Oracle for other resources but **I did not test it for LaunchInstance**; if the launch is
refused (404), widen it by the permission the error names. Never use `manage all-resources` or tenancy admin.

## Instance principals (tool running on an existing OCI VM)
Create a Dynamic Group (e.g. `ALL {instance.id = '<host instance OCID>'}`) and use `Allow dynamic-group <name> to …` with the same statements.
Set `[oci] auth = "instance_principal"` and `tenancy_ocid`. Prefer this over copying an API key onto the VM. The signer's token
refresh talks to OCI auth endpoints; the tool waits out any cooldown before creating it.
