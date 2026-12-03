pub mod cache {
    pub mod model {
        tonic::include_proto!("example.catalog.benchmark.cache.model");
    }
    pub mod service {
        tonic::include_proto!("example.catalog.benchmark.cache.service");
    }
}

pub mod envoy {
    pub mod service {
        pub mod accesslog {
            pub mod v3 {
                tonic::include_proto!("envoy.service.accesslog.v3");
            }
        }
    }
}
