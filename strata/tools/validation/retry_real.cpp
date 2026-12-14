// Run on an isolated copy of the synthetic 350k two-stage fixture, never the active namespace.
#include "strata/core/conversation_spill.hpp"
#include "strata/core/conversation_memory.hpp"
#include <fstream>
#include <iostream>
#include <sys/resource.h>
#include <cstdlib>
using namespace strata::core;
namespace fs = std::filesystem;
constexpr uint64_t MiB = 1ULL << 20;
void require(bool ok, const std::string& reason) {
    if (!ok) throw std::runtime_error(reason);
}
int main(int argc, char** argv) {
    require(argc==3, "usage: retry_real target.session isolated-directory");
    const fs::path path=argv[1], dir=argv[2];
    require(!fs::exists(dir), "test directory already exists");
    const uint64_t size = fs::file_size(path);
    require(size>4096*MiB && size<6144*MiB, "unexpected fixture size");
    const auto memory=sample_host_memory();
    require(memory && memory->available > size+4096*MiB, "not enough spare memory for replay");
    std::ifstream input(path, std::ios::binary);
    SessionFileIdentity id;
    input.seekg(16);
    input.read(reinterpret_cast<char*>(&id.model),8);
    input.read(reinterpret_cast<char*>(&id.config),8);
    require(bool(input), "fixture header");
    SessionReadLimits lim;
    lim.expected_stages=1;
    lim.max_file_bytes=6144*MiB;
    lim.max_tokens=524288;
    ConversationSpill tier;
    std::string why;
    require(tier.open(dir, 8192*MiB, why),why);
    uint64_t key=0;
    {
        SavedConversation a;
        size_t n=0;
        require(session_file_read(path.string(),id,a,n,why,lim),why);
        require(a.live.ids.size()>=350064 && a.live.ids.size()<=350080,"wrong snapshot");
        require(tier.put(a,id,why,&key),why);
    }
    const auto bytes=tier.bytes();
    const auto file=tier.entry(0).file;
    std::cout << "serial=" << key << " size=" << bytes << std::endl;
    SavedConversation back;
    auto intact=[&] {
        auto e=tier.find(key);
        return e && !e->reading && tier.bytes()==bytes && fs::file_size(file)==bytes;
    };
    // Replay the historic 235 MiB shortage against this image's actual allocation request.
    uint64_t need_seen=0;
    lim.admit=[&](uint64_t need,std::string&) {
        need_seen=need;
        return conversation_memory_admit(need+2048*MiB-235*MiB,need,2048*MiB);
    };
    require(!tier.take_serial(key,id,lim,back,why) && need_seen && intact(),"admission lost snapshot");
    std::cout << "admission denied; need=" << (need_seen>>20) << " MiB; index, file, budget intact" << std::endl;
    lim.admit={};
    struct rlimit old;
    require(getrlimit(RLIMIT_AS,&old)==0,"getrlimit");
    struct rlimit low=old;
    low.rlim_cur=1024*MiB;
    require(setrlimit(RLIMIT_AS,&low)==0,"setrlimit");
    bool success=tier.take_serial(key,id,lim,back,why);
    require(setrlimit(RLIMIT_AS,&old)==0,"restore limit");
    require(!success && intact(),"allocation failure lost snapshot");
    std::cout << "process-only allocation refusal: " << why << std::endl;
    fs::rename(file,dir/"unavailable");
    require(!tier.take_serial(key,id,lim,back,why) && tier.find(key) && tier.bytes()==bytes,"I/O lost index");
    fs::rename(dir/"unavailable",file);
    require(intact(),"I/O lost file");
    std::cout << "I/O retryable: " << why << std::endl;
    require(tier.take_serial(key,id,lim,back,why),why);
    require(!tier.find(key) && !tier.bytes() && !fs::exists(file),"success did not consume");
    std::cout << "RETRY_OK serial=" << key << " tokens=" << back.live.ids.size() << " stages=" << 1+back.stage_images.size() << std::endl;
    tier.close();
}
