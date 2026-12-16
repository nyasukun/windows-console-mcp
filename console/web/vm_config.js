export function config(vm) {
  return `${vm.vcpus} vCPU · ${vm.ram_mib.toLocaleString()} MiB · ${vm.disk_gib} GiB`;
}
